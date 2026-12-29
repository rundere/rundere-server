"""Durable, background Discovery orchestration (SPEC-3.2 §6).

The deterministic tier is fast, but the LLM tier is minutes-to-hours and must
survive a restart — so a Discovery run is a DURABLE `DiscoveryRun` row, not the
in-memory job registry (app/review/jobs.py). This module runs BOTH tiers on a
single background worker (§6.1): the request returns immediately with a
self-polling panel, and findings stream in as each resolver completes.

State machine, all on the row:
  * launch() creates the row (status=running) and submits the worker.
  * the worker writes phase/done/total as it goes and finalizes status=done.
  * a run orphaned by a restart is caught by running_run(): the row still says
    `running` but its id is not in this process's _LIVE set, so the next poll
    marks it `failed` (re-run to recover).

One worker (single-threaded executor) + a per-trip guard in the route means one
run per trip at a time; a second trip queues behind the first.
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timezone

from app import linked_places
from app.db import SessionLocal
from app.trips import proposals
from app.models import DiscoveryRun, Trip, TripActivity
from discover.places import derive_locations
from discover.resolvers import ResolverContext
from discover.runner import (_in_scope_keys, _plan_tasks, _prune_stale_drafts,
                            _upsert)

log = logging.getLogger("yonder.discovery.jobs")

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tx-discovery")
_LOCK = threading.Lock()
_LIVE: set[str] = set()          # run ids executing in THIS process


def _now() -> datetime:
    return datetime.now(timezone.utc)


def running_run(session, trip_id: str, user_id: str | None = None) -> DiscoveryRun | None:
    """This person's live run on the trip, or None (4.1: runs are per person). A
    row that says `running` but whose id is not in _LIVE was orphaned by a
    restart — mark it failed and return None."""
    run = (session.query(DiscoveryRun)
           .filter(DiscoveryRun.trip_id == trip_id, DiscoveryRun.user_id == user_id)
           .order_by(DiscoveryRun.started_at.desc()).first())
    if run is None or run.status != "running":
        return None
    with _LOCK:
        live = run.id in _LIVE
    if live:
        return run
    run.status = "failed"
    run.error = "interrupted — the app restarted mid-run; re-run to recover"
    run.finished_at = _now()
    session.commit()
    return None


def launch(trip_id: str, *, resolve_airport, geocoder, det_resolvers,
           llm_resolvers, home_profiles, excluded, discovery_profile,
           nationality, base_currencies, today, user_id: str | None = None,
           topic: str | None = None, place_key: str | None = None) -> str:
    """Create the run row and submit the worker. Returns the new run id. The run
    (and so every finding it writes) belongs to `user_id` — the person whose
    profile, nationality, currency and homes the inputs came from.

    `topic` (and optionally `place_key`) makes it a TARGETED refresh
    (YONDER-238): only that topic — for every place, or just that one — runs,
    so "update the weather for Lisbon" doesn't redo the whole suite."""
    with SessionLocal() as s:
        run = DiscoveryRun(trip_id=trip_id, user_id=user_id, status="running",
                           phase="starting", started_at=_now(),
                           params={"topic": topic, "place_key": place_key} if topic else None)
        s.add(run)
        s.commit()
        run_id = run.id
    with _LOCK:
        _LIVE.add(run_id)
    _EXECUTOR.submit(
        _execute, run_id, trip_id, resolve_airport=resolve_airport,
        geocoder=geocoder, det_resolvers=det_resolvers, llm_resolvers=llm_resolvers,
        home_profiles=home_profiles, excluded=excluded,
        discovery_profile=discovery_profile, nationality=nationality,
        base_currencies=base_currencies, today=today, topic=topic, place_key=place_key)
    return run_id


def task_key(resolver, place) -> str | None:
    """The place_key a (resolver, place) task writes its finding under."""
    return place.country if resolver.scope == "country" else place.city_key


# A source that failed at least this share of its calls in a run (and at least
# MIN_CALLS of them) alerts the admin (YONDER-253, D-197); a later run where it
# mostly worked sends "recovered".
FAIL_SHARE, MIN_CALLS = 0.5, 3


def report_sources(during: dict) -> None:
    """Tell the admin how SearXNG, Open-Meteo and Frankfurter did in this run."""
    from app import notify
    from discover import health
    for source, st in during.items():
        if st.calls < MIN_CALLS:
            continue                      # too few calls to judge either way
        bad = st.failed / st.calls >= FAIL_SHARE
        noun = "searches" if source == health.SEARXNG else "requests"
        detail = (f"in the last Discovery run, {st.failed} of {st.calls} {noun} failed"
                  + (f" ({st.empty} came back empty)" if st.empty else ""))
        if st.engines:
            detail += " — engines not answering: " + ", ".join(
                name for name, _ in st.engines.most_common(5))
        notify.report(f"research-run:{source}", not bad, category="research",
                      label=f"{health.LABELS.get(source, source)} during Discovery",
                      detail=detail + ". Findings from it may be missing.", threshold=1)


def _execute(run_id: str, trip_id: str, *, resolve_airport, geocoder,
             det_resolvers, llm_resolvers, home_profiles, excluded,
             discovery_profile, nationality, base_currencies, today,
             topic: str | None = None, place_key: str | None = None) -> None:
    """The worker body. Its OWN session (it runs off-request). Commits after each
    finding so the poll panel streams them in. Directly callable in tests."""
    from discover import health
    before = health.snapshot()
    try:
        with SessionLocal() as s:
            trip = s.get(Trip, trip_id)
            run = s.get(DiscoveryRun, run_id)
            if trip is None or run is None:
                return
            run.phase = "deriving locations"
            s.commit()
            # D-252: planning uses firm items; a pure proposal counts for nothing.
            acts = proposals.counting(s.query(TripActivity).filter(
                TripActivity.trip_id == trip_id).all())
            # On a trip on another server, where the person says they are going (D-297).
            chosen = linked_places.derived(s, trip)
            derived = chosen or derive_locations(acts, resolve_airport=resolve_airport,
                                                 geocoder=geocoder)
            if excluded:
                derived.places = [p for p in derived.places
                                  if p.place_key not in excluded]
            homes = list(home_profiles or [])
            det_tasks, home_skipped = _plan_tasks(derived, det_resolvers, homes,
                                                  trip.start_date)
            llm_tasks, _ = _plan_tasks(derived, llm_resolvers, homes, trip.start_date)
            if topic:                            # a targeted refresh (YONDER-238)
                keep = lambda t: t[0].topic == topic and (
                    place_key is None or task_key(*t) == place_key)
                det_tasks = [t for t in det_tasks if keep(t)]
                llm_tasks = [t for t in llm_tasks if keep(t)]
            run.total = len(det_tasks) + len(llm_tasks)
            run.params = {"countries": derived.countries, "cities": derived.cities,
                          "dropped": len(derived.dropped),
                          "home_skipped": home_skipped, "excluded": sorted(excluded),
                          "topic": topic, "place_key": place_key}
            s.commit()

            from discover import langdata
            ctx = ResolverContext(
                start_date=trip.start_date, end_date=trip.end_date,
                today=today or date.today().isoformat(),
                base_currencies=tuple(base_currencies),
                discovery_profile=discovery_profile, nationality=nationality,
                phrasebook=langdata.phrasebook(s), regional_map=langdata.regional_map(s),
                generated_languages=langdata.generated_languages(s))

            # What a model or a web search is told holds nothing the host wrote, its dates
            # included: only those the person gave.
            asked = ctx
            if chosen is not None:
                start, end = linked_places.dates(s, trip)
                asked = replace(ctx, start_date=start, end_date=end)

            done = 0
            for resolver, place, told in [*((*t, ctx) for t in det_tasks),
                                          *((*t, asked) for t in llm_tasks)]:
                run.phase = f"{resolver.topic} · {place.label}"
                run.done = done
                s.commit()
                try:
                    finding = resolver.resolve(place, told)
                except Exception:
                    log.exception("discovery: %s failed for %s on trip %s",
                                  resolver.topic, place.label, trip_id)
                    finding = None
                if finding is not None:
                    _upsert(s, run, trip_id, finding)
                    langdata.persist_finding_generated(s, finding.data)
                done += 1
                run.done = done
                s.commit()                       # stream the finding in

            if not topic:        # a targeted refresh never prunes the rest of the suite
                _prune_stale_drafts(s, trip_id, _in_scope_keys(derived), run.user_id)
            run.done = run.total
            run.status = "done"
            run.phase = "done"
            run.finished_at = _now()
            s.commit()
        report_sources(health.delta(before, health.snapshot()))
    except Exception as ex:                      # pragma: no cover - defensive
        log.exception("discovery run %s failed", run_id)
        try:
            with SessionLocal() as s2:
                run = s2.get(DiscoveryRun, run_id)
                if run is not None:
                    run.status = "failed"
                    run.error = str(ex)
                    run.finished_at = _now()
                    s2.commit()
        except Exception:
            pass
    finally:
        with _LOCK:
            _LIVE.discard(run_id)
