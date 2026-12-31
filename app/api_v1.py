"""Yonder 4.0 Phase 3 — the JSON `/api/v1` surface (SPEC-4 Workstream A).

The first machine-readable API: it feeds the iOS app's read-only offline cache
and its online writes (share-to-app, review actions). Every route reuses the
existing service layer and `app/scope.py`, so the API and the HTMX UI never
disagree on what a user may see.

Auth: every route requires a bearer access token (`Depends(authn.current_user)`)
— independent of TX_AUTH_REQUIRED; the API is always authenticated. Blob-shaped
columns (activity `values`, finding `data`) are passed through as-is.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import (APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, Response,
                     UploadFile)
from fastapi import Path as PathParam
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import (authn, expenses as expenses_svc, journal as journal_svc,
                 places as places_svc, scope)
from app.db import get_session
from app.models import (DiscoveryFinding, DiscoveryRun, JournalEntry, PackingItem,
                        PackingPlan, SavedPlace, TravelItem, TravelerIdentity, Trip,
                        TripActivity, TripTraveler, User)

router = APIRouter(prefix="/api/v1")
log = logging.getLogger("rundere.api")


def _utc(v: datetime | None) -> datetime | None:
    """D-224: an instant leaves the API with its offset. Stored instants are UTC
    (a naive value is UTC, D-142), but SQLite hands them back naive, and a
    zone-less ISO string reads as wall-clock time on a phone."""
    if v is None:
        return None
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)


# When something happened (created_at, captured_at, a Discover run). Trip
# wall-clock times (`starts_at`, trip dates) stay zone-less strings (D-224).
Instant = Annotated[datetime | None, AfterValidator(_utc)]


# --------------------------------------------------------------------------- schemas
class TripSummary(BaseModel):
    id: str
    name: str
    start_date: str | None = None
    end_date: str | None = None
    source: str
    owner_id: str | None = None
    activity_count: int = 0
    # YONDER-177: the airport codes the trip's flights visit, in flight order, no
    # repeats ("LHR", "NRT", "KIX") — the app's Upcoming cards. Real 3-letter codes only.
    airports: list[str] = []
    # YONDER-239: the trip's free-text notes (the web trip modal's Notes), and
    # whether the caller may edit the trip — false for a view-only share (D-122),
    # so the app can hide Edit instead of meeting a 403.
    notes: str | None = None
    can_edit: bool = False
    # D-199 (YONDER-185): the caller's tier on the trip — owner | traveller |
    # admin (edit through admin sharing) | viewer (a view-only share). `can_edit`
    # stays for older app builds; it is true exactly when my_role isn't viewer,
    # except on a linked trip (`hosted_on`), where it is always false.
    my_role: str = "viewer"
    # SPEC-16 §4 (capability households): the caller sees it only because someone in their
    # household shares new trips. List it apart, and never as their next trip or countdown.
    via_household: bool = False
    # Whether the caller may add, change, move and cancel timeline items: with
    # `can_edit`, and also on a trip on another server that takes their changes
    # (SPEC-14 §9). There nothing else can be changed, an item can't be deleted, and
    # a change can fail because that server is down (503) or the item is newer (409).
    can_edit_items: bool = False
    # Whether the caller has a Discover and a packing list of their own here: with
    # `can_edit`, and also as a traveller on a trip on another server (D-297).
    can_plan: bool = False
    # D-259 Match my next trip: the trip's own theme (an editor's override, None =
    # use the proposal) and the theme the local model proposed from its
    # destinations and months (None until made, or with AI off).
    theme: str | None = None
    theme_suggestion: str | None = None
    # D-269 (capability cancellation): the person called the trip off. It stays
    # whole; `cancel_reason` is their own words.
    cancelled: bool = False
    cancelled_at: Instant = None
    cancel_reason: str | None = None
    # SPEC-14 §8 (capability linked_trips): set on a copy of a trip on another
    # server: that server's address, and when the copy was last like it. The copy
    # is `my_role: viewer`, or `traveller` when that server takes the caller's changes
    # (see `can_edit_items`), and its `owner_id` is null: the owner is over there.
    hosted_on: str | None = None
    refreshed_at: Instant = None
    # D-286 (capability household_accounts): the username of the trip's owner when the
    # caller sees it only for managing that account. To look at, not to change or export.
    managed_account: str | None = None


class PlaceOut(BaseModel):
    key: str | None = None
    label: str | None = None
    city: str | None = None
    country: str | None = None
    lat: float | None = None
    lon: float | None = None


class ActivityFieldOut(BaseModel):
    key: str
    label: str
    value: Any
    kind: str = "text"          # text | textarea | url | datetime-local


class ActivityOut(BaseModel):
    id: str
    type: str
    starts_at: str | None = None
    values: dict[str, Any] = {}
    # Rendered view of `values`, from the same activity-type registry the web
    # timeline uses — so clients show identical titles, labels and map links.
    type_label: str | None = None
    title: str | None = None
    subtitle: str | None = None
    ends_at: str | None = None
    start_label: str | None = None      # "Departure", "Check-in", …
    end_label: str | None = None        # "Arrival", "Check-out", …
    # 4.1: which of the trip's travellers this is for. EMPTY = everyone on the
    # trip (the default; ids are TravelerOut.id from the snapshot's roster).
    traveler_ids: list[int] = []
    fields: list[ActivityFieldOut] = []  # labelled, non-empty, display order
    map_query: str | None = None        # place text to hand to a maps app
    map_url: str | None = None          # the saved Google/Apple Maps link, else a Google search
    # Where it is: {"points": [{role, label, lat, lon}], "route": {polyline
    # (polyline6), distance_km, duration_minutes}} — null until located.
    geo: dict | None = None
    # D-252/D-253 (SPEC-8 §16.5, capability timeline_proposals): the firm times
    # are `starts_at`/`ends_at` above; these are the proposal. All null for a
    # viewer, who never sees a proposal (§16.2). `plan_status` is firm |
    # proposed (no firm date); `counts` = whether planning uses the item.
    plan_status: str | None = None
    counts: bool | None = None
    proposed_starts_at: str | None = None
    proposed_ends_at: str | None = None
    proposed_by: str | None = None       # a display name; null = the server (hotel times)
    # D-268 (capability cancellation): cancelled by hand. It stays on the
    # timeline and counts for nothing (`counts` is false). Left out of the trip
    # snapshot unless `include_cancelled=true`, so an app that doesn't know the
    # field never shows a cancelled item as live.
    cancelled: bool = False
    cancelled_at: Instant = None
    cancel_reason: str | None = None


class TravelerOut(BaseModel):
    id: int
    display_name: str
    role: str
    kind: str
    # D-199: true when a Run·dere account is linked to this person (they can sign
    # in); false for a guest who is only on the roster.
    has_account: bool = False


class AttributionOut(BaseModel):
    """A data licence's required credit, to show wherever the finding is shown
    (e.g. "Weather data by Open-Meteo.com", linking `url`)."""
    text: str
    url: str
    license: str | None = None


class FindingOut(BaseModel):
    id: str
    topic: str
    place_key: str | None = None
    body_md: str | None = None
    data: Any = None
    confidence: str | None = None
    status: str
    sources: Any = None
    locked: bool = False        # approved/edited on a lockable topic: nobody overwrites it
    external: bool = False      # written by an external AI agent over MCP/API
    agent: str | None = None    # which one (its OAuth app / API token name)
    # YONDER-411: what an edit sends (body | summary | languages | rates) and
    # whether it can be locked, so an app offers the right editor.
    edit_kind: str | None = None
    lockable: bool = False
    # Open-Meteo weather is CC BY 4.0: clients show this wherever they show the
    # finding. None when the data needs no credit.
    attribution: AttributionOut | None = None


class DiscoveryItemOut(BaseModel):
    """A place, event or activity inside a Food & Drink or Events & Activities
    finding (4.5, YONDER-147). `finding_id` ties it to its city's write-up."""
    id: str
    finding_id: str
    topic: str
    place_key: str
    kind: str
    name: str
    neighbourhood: str | None = None
    address: str | None = None
    lat: float | None = None
    lon: float | None = None
    website: str | None = None
    what_to_get: str | None = None
    price_tier: int | None = None
    starts_on: str | None = None
    ends_on: str | None = None
    when_text: str | None = None
    venue: str | None = None
    details: str | None = None
    duration: str | None = None
    booking: bool | None = None
    sources: Any = None
    extra: Any = None
    origin: str = "local"
    agent: str | None = None
    hidden: bool = False
    hidden_reason: str | None = None        # not_my_thing | closed | been_there
    edited: bool = False
    activity_id: str | None = None


class PackingItemOut(BaseModel):
    id: str
    item_key: str
    label: str
    category: str
    quantity: int
    bag: str | None = None
    status: str
    reason: str | None = None


class PackingOut(BaseModel):
    # Whose list this is, for the apps' "Packing list for <name>" label: lists
    # are always the caller's own (D-123, SPEC-5 §6.7.8).
    for_name: str | None = None
    generated_at: Instant = None
    archetypes: Any = None
    warnings: Any = None
    tasks: Any = None
    # YONDER-411: the bags this list is packed into, in order (PUT …/packing/bags).
    bag_ids: list[str] = []
    items: list[PackingItemOut] = []


class CaptureLite(BaseModel):
    id: str
    kind: str
    headline: str | None = None
    created_at: Instant = None


class TripRateOut(BaseModel):
    """One row of the trip's shared rate table (D-195): 1 `currency` = `rate`
    `quote` for `rate_date`; `as_of` is the day the feed published it."""
    currency: str
    quote: str
    rate_date: str
    rate: str
    as_of: str | None = None
    source: str                            # frankfurter | discover
    fetched_at: Instant = None


class DiscoveryPlaceOut(BaseModel):
    """One place Discovery will research on a trip, for the caller (YONDER-264).
    `is_home`: home, never researched. `home_country`: in the home country, so the
    local topics are skipped. `excluded`: the caller chose to skip it."""
    key: str
    label: str | None = None
    city: str | None = None
    country: str | None = None
    lat: float | None = None
    lon: float | None = None
    sources: list[str] = []
    is_home: bool = False
    home_country: bool = False
    excluded: bool = False


class DiscoveryPlacesOut(BaseModel):
    places: list[DiscoveryPlaceOut] = []
    countries: list[str] = []
    # Places named on the trip that couldn't be verified (shown, never guessed).
    dropped: list[str] = []


class DiscoveryPlaceIn(BaseModel):
    excluded: bool


class DiscoveryStatusOut(BaseModel):
    """The caller's OWN Discovery run on a trip (YONDER-238; runs are per person,
    4.1) — what the app's Run / Refresh button and progress bar poll."""
    running: bool = False
    phase: str | None = None
    done: int = 0
    total: int = 0
    pct: int = 0
    # D-157: an ended trip can't be researched; `ended_message` says why.
    ended: bool = False
    ended_message: str | None = None
    # The latest run: running | done | failed | cancelled, None = never run.
    # The error text stays server-side (it can carry provider detail).
    last_status: str | None = None
    last_started_at: Instant = None
    last_finished_at: Instant = None
    # What the latest run covered: None = the whole suite, else one topic
    # (and one place) — a targeted refresh.
    last_topic: str | None = None
    last_place_key: str | None = None


class DiscoverIn(BaseModel):
    """Optional: refresh one topic (weather, currency, food…), or one topic for
    one place (`place_key` as on the finding, e.g. "PT:Lisbon"), instead of
    the whole suite."""
    topic: str | None = None
    place_key: str | None = None


class TripSnapshot(BaseModel):
    trip: TripSummary
    activities: list[ActivityOut] = []
    travelers: list[TravelerOut] = []
    places: list[PlaceOut] = []
    discovery: list[FindingOut] = []
    discovery_items: list[DiscoveryItemOut] = []
    discovery_profile: Any = None          # the caller's own preferences (4.5)
    # D-251: everyone's constraints combined, unattributed; editors only (else None).
    # D-289: only of those who said yes; `not_included` names the others.
    trip_preferences: Any = None
    packing: PackingOut | None = None
    captures: list[CaptureLite] = []
    # The newest stored rate per currency into the trip's balance currency —
    # the app's calculator uses these over the Discover snapshot, no live call
    # (D-195). Older than today → offer "Update rate for today" (rates refresh).
    trip_rates: list[TripRateOut] = []


class ReviewItemOut(BaseModel):
    id: str
    bucket: str
    # What the row is, as the web Inbox labels it (YONDER-424, YONDER-426): the
    # bucket, or `ignored`, which no bucket holds. null = not checked yet.
    state: str | None = None     # attention | waiting | ready | staged | logged | ignored
    state_label: str | None = None
    # Whether the caller may change it (YONDER-427). False for view-only
    # support access (D-211) and on a demo server (D-198): the writes would 403.
    can_edit: bool = True
    kind: str | None = None
    headline: str | None = None
    subline: str | None = None
    reference: str | None = None
    note: str | None = None
    reason_codes: list[str] = []
    blocked: bool = False
    confidence: float | None = None
    created_at: Instant = None


class ReviewListOut(BaseModel):
    counts: dict[str, int]
    to_process: int = 0          # captured but not processed yet (the funnel's first stage)
    items: list[ReviewItemOut]


class ReviewFieldOut(BaseModel):
    """One editable field of a capture (same specs as the web detail pane)."""
    label: str
    path: str                    # JSON pointer; PATCH `fields` keys
    kind: str                    # text | datetime | select | number | currency | date (D-263)
    value: str = ""
    tz: str | None = None        # datetime: the place's zone (display only)
    precision: str | None = None  # datetime: date | datetime
    options: list[str] | None = None
    missing: bool = False        # required and empty — why it can't log yet
    editable: bool = True
    group: str | None = None     # "costs": the booking's price (D-263)


class TravelerOptionOut(BaseModel):
    """One person to pick. Lists come in the server's order (YONDER-428): the
    capture's owner, then people with a login, then guests, each by name."""
    id: str                      # passengers: identity id (str); who: traveller id
    name: str
    kind: str | None = None      # self | guest
    has_account: bool = False    # can sign in (D-199); false = a guest
    selected: bool = False


class TripOptionOut(BaseModel):
    id: str
    name: str
    start_date: str | None = None
    end_date: str | None = None
    contains: bool = False       # the trip's dates contain the capture's
    selected: bool = False


class ReviewCostsOut(BaseModel):
    """D-263: how a booking's price will reach the trip's Costs. The amounts
    themselves are `fields` with group "costs"; PATCH `costs_off` and
    `cost_payer_id` to change these."""
    off: bool = False                  # log no costs for this booking
    priced: bool = False               # it has a total, paid or due amount
    paid: bool = False                 # something was paid, so an Actual is logged
    payer_id: int | None = None        # who paid; defaults to whoever captured it
    payers: list[TravelerOptionOut] = []   # the trip's travellers, once it's filed


class ReviewItemDetail(ReviewItemOut):
    """GET /review/{id}: everything the review screen shows and edits."""
    note: str | None = None
    action_hint: str | None = None
    stages: Any = None
    fields: list[ReviewFieldOut] = []
    locked_fields: list[str] = []            # human-corrected pointers (D-13)
    violations: list[str] = []
    writes: Any = None                       # what logging would write, per target
    collection_name: str | None = None
    trip_id: str | None = None
    # Flights: "Who flew" — chosen from Travellers, never free text.
    passengers: list[TravelerOptionOut] | None = None
    passenger_names_unmatched: list[str] = []
    # People in the caller's household whom the booking names and nobody has ticked
    # (SPEC-16 §4). They are in `passengers`; ticking one puts them on the trip. Only
    # ever filled for the capture's owner.
    passenger_names_in_household: list[str] = []
    # Others filed to a 2+ traveller trip: "Who is this for" (that trip's roster).
    who: list[TravelerOptionOut] | None = None
    trip_options: list[TripOptionOut] = []   # trips the caller can FILE into
    # D-263: a priced booking's Costs controls (null for notes and unknowns).
    costs: ReviewCostsOut | None = None
    can_approve: bool = False
    can_unapprove: bool = False
    can_ignore: bool = False


class ReviewPatch(BaseModel):
    fields: dict[str, str | None] | None = None   # {path: value} — editable fields only
    passengers: list[str] | None = None           # flights: identity ids ([] clears)
    traveler_ids: list[int] | None = None         # others: that trip's traveller ids
    costs_off: bool | None = None                 # D-263: log no costs for it
    cost_payer_id: int | None = None              # D-263: who paid (that trip's traveller)
    approve: bool = False                         # "Save & approve"


class ReviewActionOut(BaseModel):
    ok: bool
    message: str | None = None
    changed: list[str] = []
    item: ReviewItemDetail


class CommitIn(BaseModel):
    dry_run: bool = True


class JobOut(BaseModel):
    id: str
    kind: str
    phase: str | None = None
    done: int = 0
    total: int = 0
    current: str | None = None
    finished: bool = False
    error: str | None = None
    toast: str | None = None
    details: list[str] = []


class NextTripOut(BaseModel):
    id: str
    name: str
    start: str | None = None
    end: str | None = None
    in_progress: bool = False
    days_until: int | None = None


class MomentOut(BaseModel):
    """One moment on the viewer's timeline (YONDER-177, D-172): an activity's start
    or end. `at` is its local wall-clock time as stored ("YYYY-MM-DDTHH:MM", or a
    bare date); `label` is what it's called ("Check-in", "Drop-off", "Departure")."""
    edge: str                           # "start" | "end"
    at: str
    label: str
    trip_id: str
    trip_name: str = ""
    activity: ActivityOut


class DashboardOut(BaseModel):
    next_trip: NextTripOut | None = None
    # D-172: the soonest moment still ahead (a multi-day booking never holds it for
    # its whole span), and what's under way now as each item's end moment.
    next_activity: MomentOut | None = None
    in_progress: list[MomentOut] = []
    # YONDER-250 (SPEC-11 §6): the next moments within `window_h`, across every trip,
    # soonest first; the first is `next_activity`. The Apple Watch rolls forward
    # through it instead of rebuilding the list from one trip's cached snapshot.
    upcoming: list[MomentOut] = []
    counts: dict[str, int]
    capture: dict[str, int]
    trip_count: int
    upcoming_count: int


class CaptureIn(BaseModel):
    url: str | None = None
    html: str | None = None          # shared page HTML (bookmarklet-style)
    travel_date: str | None = None
    travel_time: str | None = None
    end_date: str | None = None
    timezone: str | None = None
    mode: str | None = None          # directions: car / transit / walk (SPEC-4 §3)
    collection_id: str | None = None
    trip_id: str | None = None       # a Yonder trip to file it under (pinned)
    title: str | None = None
    notes: str | None = None


class CaptureOut(BaseModel):
    batch_id: str                   # "" when the link was a place (D-209): nothing to process
    status: str = "received"        # received | saved_place
    place_id: str | None = None     # a saved place's id (status saved_place)
    outcome: str | None = None      # created | revived | duplicate | … (as POST /places)


class AssignTripIn(BaseModel):
    trip_id: str


class TripIn(BaseModel):
    """A new hand-made trip (YONDER-404), the web's New trip form."""
    name: str
    start_date: str | None = None
    end_date: str | None = None
    notes: str | None = None


class RosterAddIn(BaseModel):
    """Who to put on a trip: an existing traveller by `traveler_id` (one of the
    roster's `available`), or a new guest by `name` (the web's "+ Add new").
    Send exactly one."""
    traveler_id: int | None = None
    name: str | None = None


class TravelerChoiceOut(BaseModel):
    id: int
    display_name: str
    kind: str | None = None      # self | guest
    has_account: bool = False    # can sign in (D-199); false = a guest
    household: bool = False      # in the caller's household, so listed first (SPEC-16 §4)


class RosterOut(BaseModel):
    """A trip's roster. `available` is who can be added (everyone not on it,
    the web's "Add someone you've saved…"), and only for an editor."""
    travelers: list[TravelerOut] = []
    available: list[TravelerChoiceOut] = []


class TripPatch(BaseModel):
    name: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    notes: str | None = None
    # D-259: a theme id from GET /themes overrides the proposal; "" clears it.
    theme: str | None = Field(None, max_length=32)
    # D-269: true calls the trip off (kept whole), false restores it; omit =
    # unchanged. Only the owner (or an admin for an ownerless trip). The reason
    # is stored only when cancelling.
    cancelled: bool | None = None
    cancel_reason: str | None = Field(None, max_length=300)


class ActivityIn(BaseModel):
    type: str
    values: dict[str, Any] = {}
    starts_at: str | None = None
    traveler_ids: list[int] | None = None     # None/[] = everyone on the trip
    # D-253: true sends `when`/`endWhen`/`starts_at` to the proposed times
    # instead of the firm ones (capability timeline_proposals).
    propose: bool = False


class ActivityPatch(BaseModel):
    type: str | None = None
    values: dict[str, Any] | None = None
    starts_at: str | None = None
    traveler_ids: list[int] | None = None     # omit = unchanged, [] = everyone
    propose: bool = False                     # D-253: times go to the proposal, firm untouched
    # D-268: true cancels the item (kept, marked, not counted), false restores it;
    # omit = unchanged. `cancel_reason` is stored only when cancelling.
    cancelled: bool | None = None
    cancel_reason: str | None = Field(None, max_length=300)


class PackingItemPatch(BaseModel):
    status: str | None = None            # draft | packed | removed (check-off)
    quantity: int | None = None
    bag: str | None = None
    label: str | None = None


class ActivityTypeOut(BaseModel):
    key: str
    label: str
    fields: list[dict[str, Any]] = []     # {key, label, type, hint?} — the `values` keys


class SourceIn(BaseModel):
    title: str | None = None
    url: str


class ItemIn(BaseModel):
    """A place, event or activity an agent adds to a Food & Drink or Events &
    Activities finding (4.5, YONDER-148). Only `kind` and `name` are required."""
    kind: str                              # food: restaurant|cafe|bar|pub|brewery|distillery|winery|market|bakery|dessert|street_food; events: event|activity
    name: str
    neighbourhood: str | None = None
    address: str | None = None
    lat: float | None = None
    lon: float | None = None
    website: str | None = None
    what_to_get: str | None = None         # food: the dish or drink to order there
    price_tier: int | None = None          # food: 1 (cheap) – 4 (splurge)
    starts_on: str | None = None           # event: YYYY-MM-DD or YYYY-MM-DDTHH:MM
    ends_on: str | None = None
    when_text: str | None = None           # free wording, e.g. "Fridays in October"
    venue: str | None = None
    details: str | None = None             # what it is / why go
    duration: str | None = None            # activity, e.g. "3 h"
    booking: bool | None = None            # needs booking ahead
    heads_up: bool = False                 # event that affects travel (strike, holiday closures)
    source_url: str | None = None
    sources: list[SourceIn] = []


class PhraseIn(BaseModel):
    phrase: str
    meaning: str = ""
    pronunciation: str | None = None
    note: str | None = None                # when/with whom to use it (register)


class PhrasesIn(BaseModel):
    """Local phrases & register for one city (topic `language_local`)."""
    register_summary: str = ""             # how formal/informal locals are, in a paragraph
    greetings: list[PhraseIn] = []
    expressions: list[PhraseIn] = []
    etiquette: list[str] = []


class AdvisoryIn(BaseModel):
    text: str
    source_url: str                        # every safety claim carries its source


class SafetyIn(BaseModel):
    summary: str = ""                      # brief, factual, non-alarmist
    advisories: list[AdvisoryIn] = []
    scams: list[str] = []


class TransportIn(BaseModel):
    summary: str = ""                      # getting around, in a paragraph
    public_transit: str = ""
    from_airport: str = ""
    ride_hailing: list[str] = []           # apps that actually work here
    apps: list[str] = []
    tips: list[str] = []


class SafetyTransportIn(BaseModel):
    """Safety & Transport for one city (topic `safety`, 4.5) — the same
    structure the local resolver stores, so it renders as headed subsections."""
    safety: SafetyIn | None = None
    transport: TransportIn | None = None


class FindingIn(BaseModel):
    """A finding from an external agent for the caller's Discover tab (YONDER-108).
    Food/events may carry `items` (4.5); language_local carries `phrases`."""
    topic: str | None = None               # research (default) | food | events | safety | visa | plugs | packing | language_local
    title: str                             # short heading, e.g. "Hikes near Banff"
    body_md: str = ""                      # markdown; for food/events the city summary + recommendation
    place_key: str | None = None           # "CA" / "CA:Banff"; research may omit it (= whole trip)
    sources: list[SourceIn] = []
    items: list[ItemIn] | None = None      # food/events rows (replace the list unless replace_items=False)
    replace_items: bool = True
    phrases: PhrasesIn | None = None       # language_local only
    safety_transport: SafetyTransportIn | None = None   # safety only (structured)


class PackingItemIn(BaseModel):
    label: str
    category: str = "activity"
    quantity: int = 1
    bag: str | None = None


# --------------------------------------------------------------------------- helpers
def _trip_summary(session: Session, t: Trip, user, acts=None, loaded=None,
                  link=None) -> TripSummary:
    """`acts`, `loaded` (scope.Loaded) and `link` (the LinkedTrip of a copy): what a
    list has already read."""
    from app import link_client, linked_edits, linked_trips
    from app.trips import proposals
    from app.trips.routes import trip_route_codes
    # D-252: counted from what this person sees, so a viewer's count doesn't
    # give away a proposal.
    acts = proposals.active(scope.visible_activities(session, user, t, acts, loaded))   # D-268
    n = len(acts)
    flights = [a for a in acts if a.type == "flight"]
    linked = scope.is_linked(t)
    link = link or linked_trips.of(session, t)
    can_edit = scope.can_edit_trip(session, user, t, loaded)
    return TripSummary(id=t.id, name=t.name, start_date=t.start_date,
                       end_date=t.end_date, source=t.source, owner_id=None if linked else t.owner_id,
                       activity_count=n, airports=trip_route_codes(flights, limit=None),
                       notes=t.notes, can_edit=can_edit,
                       can_edit_items=can_edit or linked_edits.open_now(session, user, t, link,
                                                                        loaded),
                       my_role=scope.trip_role(session, user, t, loaded) or "viewer",
                       via_household=t.id in (loaded.household if loaded is not None else
                                              scope.household_trip_ids(session, user)),
                       theme=t.theme, theme_suggestion=t.theme_suggestion,
                       cancelled=t.cancelled_at is not None, cancelled_at=t.cancelled_at,
                       cancel_reason=t.cancel_reason,
                       can_plan=can_edit or scope.edits_through_host(session, user, t, loaded),
                       hosted_on=link_client.host_name(link.host_url) if link else None,
                       refreshed_at=link.refreshed_at if link else None,
                       managed_account=scope.managed_owner_name(session, user, t, loaded))


def _roster_travelers(session: Session, trip_id: str) -> list[TravelerOut]:
    """The trip's travellers with their names, as the snapshot and the roster
    endpoints return them."""
    from app.trips import who
    roster = session.query(TripTraveler).filter_by(trip_id=trip_id).all()
    with_login = who.with_login(session, [tt.traveler_id for tt in roster], trip_id)
    out = []
    for tt in roster:
        ident = session.get(TravelerIdentity, tt.traveler_id)
        out.append(TravelerOut(id=tt.traveler_id,
                               display_name=ident.display_name if ident else "—",
                               role=tt.role, kind=ident.kind if ident else "guest",
                               has_account=tt.traveler_id in with_login))
    # People with a login before guests (YONDER-428); the trip's own traveller
    # (role self) leads, as on the web.
    me = next((t.id for t in out if t.role == "self"), None)
    return sorted(out, key=lambda t: who.order_key(t.id, t.display_name, with_login, me))


def _activity_out(a: TripActivity, traveler_ids: list[int] | None = None, *,
                  sees: bool = False, names: dict[str, str] | None = None) -> ActivityOut:
    """`sees` = the caller may see proposals on this trip (scope.sees_proposals,
    D-252). Off by default, so a new caller leaks nothing; `names` maps
    proposer ids to display names (`_proposer_names`)."""
    from app.trips import proposals
    from app.trips import types as activity_types
    from app.trips.geo import public_geo

    v = a.values or {}
    t = activity_types.get_type(a.type)
    start_label, end_label = activity_types.time_labels(a.type)
    return ActivityOut(
        id=a.id, type=a.type, starts_at=a.starts_at, values=v,
        type_label=t.label, title=t.title(v) or None, subtitle=t.subtitle(v) or None,
        ends_at=v.get("endWhen") or None,
        start_label=start_label, end_label=end_label,
        fields=[ActivityFieldOut(key=f["key"], label=f["label"], value=f["value"],
                                 kind=f["kind"])
                for f in activity_types.detail_fields(a.type, v)],
        map_query=activity_types.map_query(a.type, v),
        map_url=activity_types.map_url(a.type, v),
        geo=public_geo(a.geo),
        traveler_ids=traveler_ids or [],
        cancelled=a.cancelled_at is not None, cancelled_at=a.cancelled_at,
        cancel_reason=a.cancel_reason,
        **({"plan_status": proposals.plan_status(a), "counts": proposals.counts(a),
            "proposed_starts_at": a.proposed_start, "proposed_ends_at": a.proposed_end,
            "proposed_by": (names or {}).get(a.proposed_by) if a.proposed_by else None}
           if sees else {}))


def _proposer_names(session: Session, acts) -> dict[str, str]:
    from app.trips import who
    return who.author_names(session, acts)


def _editor_out(session: Session, a: TripActivity, tagged: list[int]) -> ActivityOut:
    """An item someone with edit access just wrote: they see its proposal."""
    return _activity_out(a, tagged, sees=True, names=_proposer_names(session, [a]))


def _set_activity_travelers(session: Session, a: TripActivity,
                            ids: list[int]) -> list[int]:
    from app.trips import who
    off_trip = set(ids) - set(who.roster_ids(session, a.trip_id))
    if off_trip:
        raise HTTPException(400, f"not travellers on this trip: {sorted(off_trip)}")
    return who.set_travelers(session, a.id, a.trip_id, ids)


def _packing_item_out(i: PackingItem) -> PackingItemOut:
    return PackingItemOut(id=i.id, item_key=i.item_key, label=i.label,
                          category=i.category, quantity=i.quantity, bag=i.bag,
                          status=i.status, reason=i.reason)


def _packing_out(session: Session, trip_id: str, user) -> "PackingOut | None":
    uid = user.id
    plan = (session.query(PackingPlan)
            .filter(PackingPlan.trip_id == trip_id, PackingPlan.user_id == uid)
            .order_by(PackingPlan.generated_at.desc()).first())
    # 5.0 "suggested" lines (things the person doesn't own, SPEC-5 §6.7.4) are
    # web-only for now: today's apps know draft and packed (§6.8).
    items = (session.query(PackingItem)
             .filter(PackingItem.trip_id == trip_id, PackingItem.user_id == uid,
                     PackingItem.status.notin_(("removed", "suggested"))).all())
    # Surface packing when there's a plan OR any items (a user may add a custom
    # line before ever generating a plan).
    if plan is None and not items:
        return None
    from app.trips.routes import _packing_for
    return PackingOut(for_name=_packing_for(session, user) or None,
                      generated_at=plan.generated_at if plan else None,
                      archetypes=plan.archetypes if plan else None,
                      warnings=plan.warnings if plan else None,
                      tasks=plan.tasks if plan else None,
                      bag_ids=list((plan.bag_ids if plan else None) or []),
                      items=[_packing_item_out(i) for i in items])


def _snapshot(session: Session, trip: Trip, user, include_cancelled: bool = False) -> TripSnapshot:
    from app.trips import proposals
    from app.trips.routes import _airport_resolver, geocoder_for, trip_activities
    from discover.places import derive_locations

    # D-252: a viewer never sees a pure proposal.
    acts = scope.visible_activities(session, user, trip, trip_activities(session, trip.id))
    # D-268: cancelled items are sent only to a client that asks for them.
    if not include_cancelled:
        acts = proposals.active(acts)
    # D-199: a viewer gets the timeline and map only. Discover, packing, the
    # discovery profile and linked captures belong to the people travelling.
    # On a linked trip a traveller has their own Discover and packing (SPEC-14 §6.2).
    linked = scope.is_linked(trip)
    viewer = scope.trip_role(session, user, trip) == "viewer"
    from app.trips import who
    tags = who.activity_map(session, [a.id for a in acts])
    sees = scope.sees_proposals(session, user, trip)
    pnames = _proposer_names(session, acts) if sees else {}
    activities = [_activity_out(a, tags.get(a.id), sees=sees, names=pnames) for a in acts]

    travelers = _roster_travelers(session, trip.id)

    # materialized places (lat/lon) — the map/offline source
    places = []
    try:
        derived = derive_locations(proposals.active(acts), resolve_airport=_airport_resolver(),
                                   geocoder=geocoder_for(trip))
        places = [PlaceOut(key=p.place_key, label=p.label, city=p.city,
                           country=p.country, lat=p.lat, lon=p.lon)
                  for p in derived.places]
        if linked and not viewer:                       # and where they say they are going
            from app import linked_places
            have = {p.key for p in places}
            places += [PlaceOut(key=p.place_key, label=p.label, city=p.city, country=p.country,
                                lat=p.lat, lon=p.lon)
                       for p in linked_places.derived(session, trip).places
                       if p.place_key not in have]
    except Exception:                                   # never fail the snapshot on geocode
        places = []

    if viewer:
        return TripSnapshot(trip=_trip_summary(session, trip, user), activities=activities,
                            travelers=travelers, places=places)

    # discovery findings — PER-USER (4.1): the caller's own Discover tab
    discovery = [_finding_out(f)
                 for f in session.query(DiscoveryFinding)
                 .filter(DiscoveryFinding.trip_id == trip.id,
                         DiscoveryFinding.user_id == user.id).all()]

    from app.models import DiscoveryItem
    from discover.items import item_dict
    discovery_items = [DiscoveryItemOut(**item_dict(i))
                       for i in session.query(DiscoveryItem)
                       .filter(DiscoveryItem.trip_id == trip.id,
                               DiscoveryItem.user_id == user.id)
                       .order_by(DiscoveryItem.place_key, DiscoveryItem.topic,
                                 DiscoveryItem.kind, DiscoveryItem.name).all()]

    # the caller's own discovery profile, so an agent researches with it (4.5)
    discovery_profile = my_discovery_profile(session, user)
    from app.trips import trip_preferences as _trip_prefs
    trip_preferences = _trip_prefs.public(session, trip, user)

    # packing — PER-USER (D-123)
    packing = _packing_out(session, trip.id, user)

    # linked captures (light) — visible because the user can see this trip
    from app.review.summary import headline as _headline, kind_label as _kind
    captures = []
    for c in (session.query(TravelItem).filter(TravelItem.trip_id == trip.id)
              .order_by(TravelItem.created_at).all()):
        payload = (c.extraction or {}).get("payload") or {}
        captures.append(CaptureLite(id=c.id, kind=_kind(payload),
                                    headline=_headline(payload), created_at=c.created_at))

    from app import rates as rates_svc
    trip_rates = [_rate_out(r) for _, r in sorted(rates_svc.latest(session, trip).items())]
    return TripSnapshot(trip=_trip_summary(session, trip, user), activities=activities,
                        travelers=travelers, places=places, discovery=discovery,
                        discovery_items=discovery_items,
                        discovery_profile=discovery_profile,
                        trip_preferences=trip_preferences, packing=packing,
                        captures=captures, trip_rates=trip_rates)


def _review_item(v: dict, user) -> ReviewItemOut:
    return ReviewItemOut(
        id=v["id"], bucket=v["bucket"],
        can_edit=scope.can_edit_capture_of(user, v.get("owner_id")),
        state=None if v.get("state") == "all" else v.get("state"),
        state_label=v.get("state_label"), kind=v.get("kind"), headline=v.get("headline"),
        subline=v.get("subline"), reference=v.get("reference"), note=v.get("note"),
        reason_codes=v.get("reason_codes") or [], blocked=bool(v.get("blocked")),
        confidence=v.get("confidence"), created_at=v.get("created_at"))


# --------------------------------------------------------------------------- API contract (YONDER-58)
def _collect_refs(node, out: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            out.add(ref.rsplit("/", 1)[-1])
        for v in node.values():
            _collect_refs(v, out)
    elif isinstance(node, list):
        for v in node:
            _collect_refs(v, out)


def api_openapi_spec() -> dict:
    """The OpenAPI document for /api/v1 only (the app's contract): the app's
    full schema filtered to /api/v1 paths, pruned to the schemas they use.
    `scripts/dto_drift.py` checks the iOS DTOs against it."""
    from app.config import settings
    from app.main import app
    full = app.openapi()
    paths = {p: v for p, v in full.get("paths", {}).items() if p.startswith("/api/v1")}
    schemas = full.get("components", {}).get("schemas", {})
    keep: set[str] = set()
    _collect_refs(paths, keep)
    pending = list(keep)
    while pending:
        found: set[str] = set()
        _collect_refs(schemas.get(pending.pop(), {}), found)
        for name in found - keep:
            keep.add(name)
            pending.append(name)
    return {"openapi": full.get("openapi", "3.1.0"),
            "info": {"title": "Run·dere API", "version": settings.app_version,
                     "description": "Every route needs a bearer token (or a web session); "
                                    "all data is scoped to the signed-in user."},
            "paths": paths,
            "components": {"schemas": {k: schemas[k] for k in sorted(keep)},
                           "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
            "security": [{"bearer": []}]}


@router.get("/openapi.json", include_in_schema=False)
def api_openapi(user=Depends(authn.current_user)):
    """The /api/v1 contract — behind auth: servers aren't public even though
    the code is."""
    return api_openapi_spec()


@router.get("/docs", include_in_schema=False)
def api_docs(user=Depends(authn.current_user)):
    """Swagger UI for /api/v1 (behind auth; the page fetches the schema with
    your web session)."""
    from fastapi.openapi.docs import get_swagger_ui_html
    return get_swagger_ui_html(openapi_url="/api/v1/openapi.json", title="Run·dere API")


# --------------------------------------------------------------------------- themes
class ThemeSceneOut(BaseModel):
    title: str = ""
    light_url: str = Field(description="Fixed-colour scenery floor for light mode (SVG).")
    dark_url: str = Field(description="Fixed-colour scenery floor for dark mode (SVG).")
    # D-245: for apps that can't draw a fetched SVG (iOS). Transparent PNGs of the
    # same scenes at 2x and 3x of the SVG's 1440x240 points (2880x480, 4320x720).
    light_png_url: str | None = Field(None, description="Light scene, PNG at 2x.")
    dark_png_url: str | None = Field(None, description="Dark scene, PNG at 2x.")
    light_png_3x_url: str | None = Field(None, description="Light scene, PNG at 3x.")
    dark_png_3x_url: str | None = Field(None, description="Dark scene, PNG at 3x.")


class ThemeOut(BaseModel):
    id: str
    name: str
    kind: str = Field(description="base or travel.")
    version: int = Field(description="Bumped when the theme's values change; refresh "
                                     "a cached copy when it differs.")
    description: str = ""
    tags: list[str] = []
    modes: dict = Field(default_factory=dict,
                        description="light and dark: color, effect and scene colours, "
                                    "by semantic role.")
    scene: ThemeSceneOut | None = Field(None, description="None for Base (no scenery).")


class ThemesOut(BaseModel):
    version: int
    themes: list[ThemeOut]


@router.get("/themes", response_model=ThemesOut)
def api_themes(request: Request, user=Depends(authn.current_user)):
    """Every theme the server offers, from the generated manifest (SPEC-8 §15,
    D-240): palettes per mode, scene colours and the fixed-colour scene files.
    The apps draw a theme newer than their build from this; one they can't fully
    draw is used without scenery (D-146). Set yours with PATCH /auth/me."""
    from app import themes
    from app.config import settings
    return themes.manifest(settings.public_base_url or str(request.base_url))


# --------------------------------------------------------------------------- release notes
class ReleaseNotesVersionOut(BaseModel):
    version: str
    date: str | None = Field(None, description="YYYY-MM-DD; none for a version not out yet.")
    everyone: list[str] = Field(description="Short Markdown items: **bold**, `code` and "
                                            "[links](https://…) only.")
    admins: list[str] = Field(description="Setup notes for admins; always empty for "
                                          "anyone else.")


class ReleaseNotesOut(BaseModel):
    running_version: str
    seen_version: str | None = Field(None, description="The last version whose notes the "
                                                       "caller closed, on any device.")
    versions: list[ReleaseNotesVersionOut]


@router.get("/release-notes", response_model=ReleaseNotesOut)
def api_release_notes(all: Annotated[bool, Query(
                          description="Every released version, newest first, instead of "
                                      "only the ones the caller hasn't seen.")] = False,
                      user=Depends(authn.current_user)):
    """What changed in each version (SPEC-8 §14, D-234). By default only what the
    caller hasn't seen yet, newest first and at most five, the same as the web's
    What's new dialog: show it, then POST /release-notes/seen. `seen_version` is
    shared with the web, so nobody is shown the same notes twice."""
    from app import release_notes
    from app.config import settings
    vs = (release_notes.for_person(release_notes.released(), user) if all
          else release_notes.unseen(user))
    return {"running_version": settings.app_version,
            "seen_version": getattr(user, "seen_version", None), "versions": vs}


@router.post("/release-notes/seen", status_code=204)
def api_release_notes_seen(user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """The caller has seen the notes up to the running version (D-234)."""
    from app import release_notes
    if user is not None and getattr(user, "id", None) is not None:
        release_notes.mark_seen(session, user)
    return Response(status_code=204)


# --------------------------------------------------------------------------- read
@router.get("/dashboard", response_model=DashboardOut)
def api_dashboard(now: Annotated[str | None, Query(
                      pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$",
                      description="Your local wall-clock time, YYYY-MM-DDTHH:MM. Timeline "
                                  "times have no zone, so the app sends the device's time; "
                                  "the server's own clock is used when omitted.")] = None,
                  window_h: Annotated[int, Query(
                      ge=1, le=168, description="How far ahead `upcoming` looks, in hours.")] = 48,
                  limit: Annotated[int, Query(
                      ge=1, le=50, description="The most moments `upcoming` returns.")] = 12,
                  user=Depends(authn.current_user), session: Session = Depends(get_session)):
    from datetime import date

    from app.dashboard import (_capture_activity, _next_trip, _pipeline_counts,
                               _trip_status, viewer_activities)
    from app import clock
    from app.trips import nextup, who
    # The app's own clock when it sends one; else the caller's travel-profile
    # time zone; else the server's (D-172, D-187).
    now = now or nextup.now_key(clock.now_for(session, user))
    today = now[:10]
    # The viewer's own trips: never one seen only through support (D-267).
    trips = session.query(Trip).filter(scope.trip_filter(session, user, support=False)).all()
    # A trip whose last day's timeline is done is over already (D-255).
    statuses = nextup.trip_statuses(session, trips, now, user)
    # Not a trip only the household shows them (D-300): it isn't theirs to go on.
    total, theirs = len(trips), scope.household_trip_ids(session, user)
    trips = [t for t in trips if t.id not in theirs]
    nxt = _next_trip(trips, today, statuses)
    upcoming = sum(1 for t in trips
                   if t.start_date and _trip_status(t, today, statuses) == "upcoming")
    acts = viewer_activities(session, trips, now, user)
    moment, under_way = nextup.plan(acts, now)
    ahead = nextup.upcoming(acts, now, window_h=window_h, limit=limit)
    names = {t.id: t.name for t in trips}
    tags = who.activity_map(session, list({m.activity.id for m in [moment, *under_way, *ahead]
                                           if m}))
    # D-252: proposal fields only on the trips where the caller may see them.
    loaded = scope.Loaded(session, user, trips)
    sees = {t.id for t in trips if scope.sees_proposals(session, user, t, loaded)}
    pnames = _proposer_names(session, [m.activity for m in [moment, *under_way, *ahead] if m])

    def _moment(m) -> MomentOut:
        a = m.activity
        return MomentOut(edge=m.edge, at=m.at, label=nextup.label(m), trip_id=a.trip_id,
                         trip_name=names.get(a.trip_id, ""),
                         activity=_activity_out(a, tags.get(a.id), sees=a.trip_id in sees,
                                                names=pnames))

    return DashboardOut(
        next_trip=NextTripOut(**nxt) if nxt else None,
        next_activity=_moment(moment) if moment else None,
        in_progress=[_moment(m) for m in under_way],
        upcoming=[_moment(m) for m in ahead],
        counts=_pipeline_counts(session, user),
        capture=_capture_activity(session, today, user),
        trip_count=total, upcoming_count=upcoming)


@router.get("/trips", response_model=list[TripSummary])
def api_trips(support: bool = False, managed: bool = False, user=Depends(authn.current_user),
              session: Session = Depends(get_session)):
    """Your trips. `support=true` (admins) adds the trips of people who let
    admins look (support access, D-211), which stay out of the list otherwise
    (D-267); each still opens by id either way. `managed=true` does the same for the
    trips owned by the accounts you manage in your household (D-286)."""
    trips = (session.query(Trip).filter(scope.trip_filter(session, user, support=support,
                                                          managed=managed))
             .order_by(Trip.start_date.desc()).all())
    loaded = scope.Loaded(session, user, trips)
    if managed:
        scope.note_managed_list(user, trips, loaded)
    acts: dict[str, list] = {t.id: [] for t in trips}
    if trips:
        for a in session.query(TripActivity).filter(TripActivity.trip_id.in_(list(acts))).all():
            acts[a.trip_id].append(a)
    from app import linked_trips
    links = linked_trips.for_trips(session, trips)
    return [_trip_summary(session, t, user, acts[t.id], loaded, links.get(t.id)) for t in trips]


@router.get("/trips/{trip_id}", response_model=TripSnapshot)
def api_trip_snapshot(trip_id: str, include_cancelled: bool = False,
                      user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id)       # 404 if not visible
    from app import linked_trips
    from app.db import SessionLocal
    link = linked_trips.of(session, trip)
    if linked_trips.stale(link):
        # SPEC-14 §6.3: answered from the copy at once; the next call has the news.
        linked_trips.refresh_soon(SessionLocal, link.id, link.user_id)
    return _snapshot(session, trip, user, include_cancelled)


@router.get("/trips/{trip_id}/timeline.pdf",
            responses={200: {"content": {"application/pdf": {}}}})
def api_trip_timeline_pdf(trip_id: str, download: bool = False, times: bool = True,
                          addresses: bool = True, maps: bool = True, details: bool = True,
                          packing: bool = False, discover: bool = False,
                          topic: list[str] | None = Query(None),
                          user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """The trip timeline as a shareable PDF itinerary — identical to the web
    export (server-rendered). The flags choose what goes in (SPEC-8 §13,
    D-233); left out, each keeps the PDF older app builds already get.
    `packing` and `discover` add the caller's own list and Discover research,
    never for a viewer; repeat `topic` to keep only those Discover topics."""
    trip = scope.require_trip(session, user, trip_id)       # 404 if not visible
    from app.trips import pdf
    sections = pdf.Sections(times=times, addresses=addresses, maps=maps, details=details,
                            packing=packing, discover=discover,
                            topics=pdf.pick_topics(topic or [], explicit=topic is not None))
    try:
        return pdf.pdf_response(session, trip, download=download, sections=sections, user=user)
    except pdf.Busy:
        raise HTTPException(503, pdf.BUSY, {"Retry-After": str(pdf.RETRY_SECONDS)}) from None


@router.get("/review", response_model=ReviewListOut)
def api_review(bucket: str = "all", trip: str | None = None,
               user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """The Inbox. `trip` narrows it to one trip's captures, as a trip's
    "waiting in Inbox" link does on the web: ignored ones are left out there,
    since that view is about what's still to do (YONDER-426)."""
    from app.review.routes import _all_views, _counts, _to_process
    if trip:
        scope.require_trip(session, user, trip)
    # Your own captures; someone's under support access only on their trip (D-267).
    views = _all_views(session, user, trip)
    if trip:
        views = [v for v in views if v["trip_id"] == trip and v["state"] != "ignored"]
    counts = _counts(views)
    shown = views if bucket == "all" else [v for v in views if v["bucket"] == bucket]
    return ReviewListOut(counts=counts, to_process=_to_process(session, user),
                         items=[_review_item(v, user) for v in shown])


def _review_detail(session: Session, item: TravelItem, user) -> ReviewItemDetail:
    import rules as rules_module
    from app.resolving import load_enablement
    from app.review.routes import (_fields, _is_logged, _passenger_context,
                                   _rule_shape, _view, _who_context, costs_context)
    from resolve.targets import item_date_span
    v = _view(item)
    payload = v["payload"]
    violations = ([str(x) for x in rules_module.check_item(_rule_shape(item),
                                                          load_enablement(session))]
                  if item.extraction else [])
    from app.review.routes import default_traveler
    pax = _passenger_context(session, payload, default_traveler(session, item), item.owner_id,
                             item, getattr(user, "id", None))
    who_ctx = _who_context(session, item, payload)
    start, end = (item_date_span(payload) or (None, None))
    trip_opts = []
    for t in (session.query(Trip).filter(scope.filing_trip_filter(session, user))
              .order_by(Trip.start_date.desc()).all()):
        contains = bool(start and end and t.start_date and t.end_date
                        and t.start_date <= start and end <= t.end_date
                        and t.cancelled_at is None)
        trip_opts.append(TripOptionOut(id=t.id,
                                       name=(t.name or "(unnamed trip)")
                                       + (" (cancelled)" if t.cancelled_at else ""),
                                       start_date=t.start_date, end_date=t.end_date,
                                       contains=contains, selected=t.id == item.trip_id))
    trip_opts.sort(key=lambda o: 0 if o.contains else 1)
    review = item.review or {}
    ignored = review.get("action_taken") == "ignored"
    logged = _is_logged(item)
    base = _review_item(v, user).model_dump()
    # View-only (YONDER-427): every action and field says so, so an app that
    # doesn't read `can_edit` still offers nothing the server would refuse.
    edit = base["can_edit"]
    if not edit:
        trip_opts = []
    return ReviewItemDetail(
        **base, action_hint=v.get("action_hint"), stages=v.get("stages"),
        fields=[ReviewFieldOut(**{**{k: f.get(k) for k in ReviewFieldOut.model_fields
                                     if k in f},
                                  "editable": edit and f.get("editable", True)})
                for f in _fields(payload)],
        locked_fields=v.get("locked_fields") or [], violations=violations,
        writes=v.get("writes"), collection_name=v.get("collection_name"),
        trip_id=item.trip_id,
        passengers=([TravelerOptionOut(id=str(i["id"]), name=i["name"], kind=i["kind"],
                                       has_account=i["has_account"], selected=i["selected"])
                     for i in pax["identities"]]
                    if pax else None),
        passenger_names_unmatched=(pax or {}).get("unmatched") or [],
        passenger_names_in_household=(pax or {}).get("to_tick") or [],
        who=([TravelerOptionOut(id=str(t["id"]), name=t["name"], kind=t["kind"],
                                has_account=t["has_account"], selected=t["checked"])
              for t in who_ctx["travelers"]] if who_ctx else None),
        trip_options=trip_opts,
        costs=(ReviewCostsOut(**{**c, "payers": [
            TravelerOptionOut(id=str(t["id"]), name=t["name"], kind=t["kind"],
                              has_account=t["has_account"],
                              selected=t["id"] == c["payer_id"]) for t in c["payers"]]})
               if (c := costs_context(session, item, payload)) else None),
        can_approve=(edit and not ignored and not logged and v["bucket"] != "staged"
                     and not v["blocked"]),
        can_unapprove=edit and v["bucket"] == "staged" and not logged,
        can_ignore=edit and not ignored and not logged)


@router.get("/review/{item_id}", response_model=ReviewItemDetail)
def api_review_item(item_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """One capture with its editable fields, who-flew / who-is-this-for
    options, the trips it can be filed into, and what it would write."""
    item = scope.require_capture(session, user, item_id)
    return _review_detail(session, item, user)


def _action_out(session: Session, item_id: str, user, ok: bool, message: str | None = None,
                changed: list[str] | None = None) -> ReviewActionOut:
    item = scope.require_capture(session, user, item_id)       # re-read after re-resolve
    session.refresh(item)
    return ReviewActionOut(ok=ok, message=message, changed=changed or [],
                           item=_review_detail(session, item, user))


@router.patch("/review/{item_id}", response_model=ReviewActionOut)
def api_review_edit(item_id: str, body: ReviewPatch, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Correct a capture: `fields` {path: value} (paths from GET's `fields`;
    each change becomes a field lock), `passengers` (flights, identity ids),
    `traveler_ids` (others, from GET's `who`). Re-resolves on change.
    `approve: true` then approves it if it now resolves ("Save & approve")."""
    from app.review import service
    item = scope.require_capture(session, user, item_id, edit=True)
    try:
        changed = service.apply_edits(session, item, fields=body.fields,
                                      passenger_ids=body.passengers,
                                      traveler_ids=body.traveler_ids,
                                      costs_off=body.costs_off,
                                      cost_payer_id=body.cost_payer_id,
                                      strict=True, resolved_by="api")
    except service.ReviewError as e:
        raise HTTPException(400, str(e))
    ok, message = True, None
    if body.approve:
        session.refresh(item)
        ok = service.approve(session, item, resolved_by="api")
        message = None if ok else "saved, but it can't be approved yet — see note and reason_codes"
    return _action_out(session, item_id, user, ok, message, changed)


@router.post("/review/{item_id}/approve", response_model=ReviewActionOut)
def api_review_approve(item_id: str, user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    """Stage a capture for logging (nothing is written yet — see /review/commit).
    `ok: false` when it doesn't resolve yet; the item says why."""
    from app.review import service
    item = scope.require_capture(session, user, item_id, edit=True)
    ok = service.approve(session, item, resolved_by="api")
    return _action_out(session, item_id, user, ok,
                       None if ok else "can't be approved yet — see note and reason_codes")


@router.post("/review/{item_id}/unapprove", response_model=ReviewActionOut)
def api_review_unapprove(item_id: str, user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """Take back an approval that hasn't been logged yet."""
    from app.review import service
    item = scope.require_capture(session, user, item_id, edit=True)
    ok = service.unapprove(session, item)
    return _action_out(session, item_id, user, ok,
                       None if ok else "already logged — it can't be un-approved")


@router.post("/review/{item_id}/ignore", response_model=ReviewActionOut)
def api_review_ignore(item_id: str, user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """Take a capture off the pipeline; it writes nothing."""
    from app.review import service
    from app.review.routes import _is_logged
    item = scope.require_capture(session, user, item_id, edit=True)
    if _is_logged(item):
        return _action_out(session, item_id, user, False, "already logged")
    service.ignore(session, item, resolved_by="api")
    return _action_out(session, item_id, user, True)


# --------------------------------------------------------------------------- review: process + commit jobs
def _job_out(job: dict) -> JobOut:
    return JobOut(**{k: job.get(k) for k in JobOut.model_fields if job.get(k) is not None})


def _start_or_busy(user, kind: str, work):
    from app.review import jobs
    running = jobs.current_running()
    if running:
        if jobs.visible_to(running, user):
            return _job_out(running)                  # your own job: report it
        raise HTTPException(409, "another person's job is running — try again shortly")
    return _job_out(jobs.get(jobs.start(kind, work, owner=user.id)))


@router.post("/review/process", response_model=JobOut, status_code=202)
def api_review_process(user=Depends(authn.current_user)):
    """Extract + resolve the caller's captures waiting in the pipeline (the web
    "Process new captures"): their own — an admin's run also covers
    ownerless captures and users who share. Returns a job to poll at GET /api/v1/jobs/{id}."""
    from app.db import SessionLocal
    from app.review.routes import _process_toast, _run_extract_resolve

    mine = scope.snapshot(user)                         # the job outlives the request

    def work(progress):
        with SessionLocal() as s:
            # only the caller's own captures (admin: + ownerless/sharing) — YONDER-113
            summary, resolved, error = _run_extract_resolve(s, progress, user=mine)
            return _process_toast(summary, resolved, error), error

    return _start_or_busy(user, "process", work)


@router.post("/review/commit")
def api_review_commit(body: CommitIn, user=Depends(authn.current_user),
                      own_hand: bool = Depends(authn.own_hand),
                      session: Session = Depends(get_session)):
    """Log the caller's approved captures to AirTrail + AdventureLog — only
    their own (an admin: + ownerless ones), never anyone else's (D-211).
    `dry_run: true` (default) returns the exact plan and writes nothing;
    `dry_run: false` starts the irreversible write as a job (202 + JobOut)."""
    from fastapi.responses import JSONResponse

    from app.committing import commit_pending
    from app.db import SessionLocal
    from app.integrations import ClientCache
    mine = scope.capture_edit_filter(user)
    # Each capture logs to its OWNER's connections (D-150); an owner with none
    # gets Run·dere only, the AirTrail/AdventureLog targets skipped.
    if body.dry_run:
        summary = commit_pending(session, dry_run=True,
                                 item_filter=mine, clients_for=ClientCache(session))
        return {"dry_run": True, "summary": summary}

    def work(progress):
        with SessionLocal() as s:
            summary = commit_pending(s, dry_run=False, own_hand=own_hand,
                                     progress=progress, item_filter=mine,
                                     clients_for=ClientCache(s))
            parts = [f"logged {summary['writes_ok']} write(s) across {summary['items']} item(s)"]
            if summary["writes_failed"]:
                parts.append(f"{summary['writes_failed']} failed")
            if summary["skipped"]:
                parts.append(f"{summary['skipped']} already present")
            if summary.get("external_skipped"):
                parts.append(f"{summary['external_skipped']} AirTrail/AdventureLog "
                             "write(s) skipped (not connected)")
            details = [f"{plan['headline']} · {r['target']}: {r['error']}"
                       for plan in summary["plans"] for r in plan["results"]
                       if not r.get("ok") and r.get("error")]
            return ("Done — " + ", ".join(parts) + ".",
                    "some writes failed" if summary["writes_failed"] else None, details)

    job = _start_or_busy(user, "commit", work)
    return JSONResponse(job.model_dump(), status_code=202)


@router.get("/jobs/{job_id}", response_model=JobOut)
def api_job(job_id: str, user=Depends(authn.current_user)):
    """A process/commit job's progress. Only its starter can see it."""
    from app.review import jobs
    job = jobs.get(job_id)
    if not jobs.visible_to(job, user):
        raise HTTPException(404, "job not found")
    return _job_out(job)


# --------------------------------------------------------------------------- email forward (D-190)
class InboxAddressOut(BaseModel):
    enabled: bool                    # the server's mailbox is set up
    address: str | None = None       # your own forward-to address


@router.get("/capture/email-address", response_model=InboxAddressOut)
def api_inbox_address(user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Your own email-forward address (SPEC-9 D-162): forward a confirmation to
    it and it lands in your review queue. Made the first time it's asked for;
    `enabled: false` when the server's mailbox isn't set up."""
    from app import inbox
    return {"enabled": inbox.configured(), "address": inbox.user_address(session, user)}


@router.post("/capture/email-address/rotate", response_model=InboxAddressOut)
def api_inbox_rotate(user=Depends(authn.first_party_user),
                     session: Session = Depends(get_session)):
    """A new address; the old one stops working at once. First-party only: a
    connected app can't retire the address your forwarding rules use."""
    from app import inbox
    if not inbox.configured():
        raise HTTPException(409, "the email inbox isn't set up on this server")
    return {"enabled": True, "address": inbox.rotate(session, user)}


# --------------------------------------------------------------------------- write
# --------------------------------------------------------------------------- documents (YONDER-179, D-196)
# Captured files: PDF, .ics, .eml. Only the uploader ever lists or downloads
# a file (D-196); rules live in app/documents.py.
class DocumentOut(BaseModel):
    id: str
    filename: str
    content_type: str                      # application/pdf | text/calendar | message/rfc822
    size_bytes: int
    trip_id: str | None = None
    batch_id: str | None = None            # the capture it went into
    source: str
    scan_notes: str | None = None          # e.g. "has JavaScript (never run; text read only)"
    created_at: Instant = None
    removed_on: str | None = None          # when the stored copy is removed (D-196)
    purged: bool = False                   # the stored copy is already gone


class DocumentsOut(BaseModel):
    enabled: bool                          # file capture is on for this server
    reason: str | None = None              # why not, when it's off
    used_bytes: int = 0
    quota_bytes: int = 0
    max_file_bytes: int = 0
    documents: list[DocumentOut] = []


class FileCaptureOut(BaseModel):
    document: DocumentOut
    batch_id: str | None = None
    duplicate: bool = False                # you'd already captured this exact file


def _document_out(session: Session, d) -> DocumentOut:
    from app import documents
    return DocumentOut(id=d.id, filename=d.filename, content_type=d.content_type,
                       size_bytes=d.size_bytes, trip_id=d.trip_id, batch_id=d.batch_id,
                       source=d.source, scan_notes=d.scan_notes, created_at=d.created_at,
                       removed_on=documents.removal_date(session, d).isoformat(),
                       purged=d.purged_at is not None)


@router.get("/documents", response_model=DocumentsOut)
def api_documents(user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Your captured files, newest first, with how much of your quota they use.
    `enabled` says whether this server takes files at all."""
    from app import documents
    from app.config import settings
    from app.models import Document
    enabled, reason = documents.status(session)
    rows = (session.query(Document).filter(Document.owner_id == user.id)
            .order_by(Document.created_at.desc()).all())
    return DocumentsOut(enabled=enabled, reason=reason,
                        used_bytes=documents.used_bytes(session, user),
                        quota_bytes=documents.quota_bytes(user),
                        max_file_bytes=settings.document_max_mb * 1024 * 1024,
                        documents=[_document_out(session, d) for d in rows])


@router.post("/capture/file", response_model=FileCaptureOut, status_code=202)
def api_capture_file(file: UploadFile = File(...), trip_id: str | None = Form(None),
                     notes: str | None = Form(None), source: str = Form("api"),
                     user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Capture a file — a booking PDF, a calendar .ics or a saved .eml — for
    iPad drag-and-drop, the Share Extension and the web (YONDER-179). It's
    virus-scanned and stored (D-196), then extracted like any capture. Your
    exact same file again returns the first one (`duplicate`), with no new
    capture. 503 when file capture is off or the scanner is down; 413 too big
    or over quota; 415 not a PDF/.ics/.eml; 422 unsafe."""
    trip_id = (trip_id or "").strip() or None
    if trip_id:
        scope.require_trip(session, user, trip_id, edit=True)
    return _capture_file(session, user, file, trip_id=trip_id, notes=notes,
                         source=(source or "api")[:16])


def _capture_file(session: Session, user, file, *, trip_id, notes, source) -> FileCaptureOut:
    from app import documents
    from app.config import settings
    data = file.file.read(settings.document_max_mb * 1024 * 1024 + 1)
    try:
        doc, created = documents.save(session, user, data, file.filename or "",
                                      source=source, trip_id=trip_id)
    except documents.Unavailable as err:
        raise HTTPException(503, str(err)) from None
    except documents.Refused as err:
        raise HTTPException(err.status, str(err)) from None
    batch_id = doc.batch_id
    if created:
        batch_id = documents.queue_capture(session, doc, user, notes=notes, via=source)
    session.commit()
    if created:
        from app.review import autoprocess
        try:
            autoprocess.kick(user)              # D-158: start processing now
        except Exception:
            log.exception("auto-process could not start; the batch stays received")
    return FileCaptureOut(document=_document_out(session, doc), batch_id=batch_id,
                          duplicate=not created)


@router.get("/documents/{doc_id}/download")
def api_document_download(doc_id: str, user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """The file itself — yours only, always as a download, never shown inline
    (a PDF's scripts must never run in the app; D-196). 410 once removed."""
    from app import documents
    doc = documents.own(session, user, doc_id)
    if doc is None:
        raise HTTPException(404, "file not found")
    data = documents.read(doc)
    if data is None:
        raise HTTPException(410, "this file's stored copy has been removed")
    return document_response(doc, data)


def document_response(doc, data: bytes) -> Response:
    from urllib.parse import quote
    name = doc.filename or "capture"
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "'")
    return Response(content=data, media_type=doc.content_type, headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; "
                               f"filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "Cache-Control": "private, no-store"})


@router.delete("/documents/{doc_id}", status_code=204)
def api_document_delete(doc_id: str, user=Depends(authn.current_user),
                        session: Session = Depends(get_session)):
    """Delete your file now. What was extracted from it stays."""
    from app import documents
    doc = documents.own(session, user, doc_id)
    if doc is None:
        raise HTTPException(404, "file not found")
    documents.delete(session, doc)
    session.commit()
    return None


@router.post("/capture", response_model=CaptureOut, status_code=202)
def api_capture(body: CaptureIn, user=Depends(authn.current_user),
                session: Session = Depends(get_session)):
    """Share-to-app: a Maps place or directions link, a webpage URL, or shared
    page HTML. Owned by the caller (D-120). Links are routed as the capture
    page routes them (D-209): a PLACE link becomes a saved place (D-166/167),
    so a Google short link is expanded first, because the short form looks the
    same for a place and for directions."""
    from app.capture import _fetch_public_html, _looks_like_url, _queue_maps, _queue_web
    from extract import apple_maps_url, maps_url, place_url
    url = (body.url or "").strip()
    if url and not _looks_like_url(url):
        # A Maps app shares a place as text with the link inside it (YONDER-314).
        url = place_url.find_maps_link(url) or url
    is_apple = bool(url) and apple_maps_url.looks_like_apple_maps_url(url)
    # A place link wins even when the share also carried the page's HTML: Safari
    # hands over both for a Maps web page, and a place is not a booking.
    full = place_url.resolved_url(url) if url else ""   # expanded once
    if full and place_url.parse_place_url(full) is not None:
        try:
            place, outcome = places_svc.save(session, user, url=full, source="share",
                                             enrich=True)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        return CaptureOut(batch_id="", status="saved_place", place_id=place.id,
                          outcome=outcome)
    if body.html:
        bid = _queue_web(session, body.html, source_url=url or None,
                         submitted_by=user.username, travel_date=body.travel_date,
                         title=body.title, notes=body.notes, owner_user_id=user.id,
                         trip_id=body.trip_id)
    elif url and apple_maps_url.is_apple_short_link(url):
        raise HTTPException(
            422, "Apple Maps short link (maps.apple/p/…) carries no coordinates; "
                 "share the full maps.apple.com directions link")
    elif is_apple or (url and maps_url.looks_like_maps_url(url)):
        # D-210: travel_date is optional; without it the route waits in the
        # Inbox with no date yet instead of being refused (YONDER-317).
        bid = _queue_maps(session, url, submitted_by=user.username,
                          travel_date=body.travel_date, travel_time=body.travel_time,
                          end_date=body.end_date, timezone=body.timezone, mode=body.mode,
                          title=body.title, notes=body.notes,
                          collection_id=body.collection_id, owner_user_id=user.id,
                          provider="apple" if is_apple else "google", trip_id=body.trip_id)
    elif _looks_like_url(url):
        html = _fetch_public_html(url)
        if not html:
            raise HTTPException(422, "couldn't fetch that URL — share the page's HTML instead")
        bid = _queue_web(session, html, source_url=url, submitted_by=user.username,
                         travel_date=body.travel_date, title=body.title,
                         notes=body.notes, owner_user_id=user.id, trip_id=body.trip_id)
    else:
        raise HTTPException(400, "provide a url or html")
    return CaptureOut(batch_id=bid, status="received")


def assign_capture_to_trip(session: Session, user, item_id: str, trip_id: str) -> dict:
    """File a capture into a trip under the FILING rule (4.1,
    `scope.filing_trip_filter`: own, open, or one you travel on) — the same rule
    as the web picker. Being an admin, or having a view-only share, is not
    enough: 404 if the trip isn't visible, 403 if visible but not fileable.
    Pins the link so the resolver won't override a human choice."""
    from sqlalchemy.orm.attributes import flag_modified
    item = scope.require_capture(session, user, item_id, edit=True)
    trip = scope.require_trip(session, user, trip_id)        # 404 if not visible
    fileable = (session.query(Trip.id)
                .filter(Trip.id == trip.id, scope.filing_trip_filter(session, user))
                .first())
    if fileable is None:
        raise HTTPException(403, "you can only file captures into your own trips "
                                 "or trips you travel on")
    item.trip_id = trip.id
    item.review = {**(item.review or {}), "trip_pinned": True}
    flag_modified(item, "review")
    session.commit()
    return {"ok": True, "item_id": item.id, "trip_id": trip.id}


@router.post("/review/{item_id}/assign-trip")
def api_assign_trip(item_id: str, body: AssignTripIn,
                    user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Link a capture to one of the user's trips (filing rule, see
    assign_capture_to_trip)."""
    return assign_capture_to_trip(session, user, item_id, body.trip_id)


# --------------------------------------------------------------------------- write: manual trip edits (D-125)
# Line-item editing of a trip the user can EDIT (owner / traveller / admin) — the
# same hand-edits the web trip page allows, for "updates on the go". NOT the
# capture review/commit pipeline. require_trip(edit=True): 404 if not visible,
# 403 for a view-only share.
@router.patch("/trips/{trip_id}", response_model=TripSummary)
def api_update_trip(trip_id: str, body: TripPatch,
                    user=Depends(authn.current_user), session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    dates_before = (trip.start_date, trip.end_date)
    if body.name is not None and body.name.strip():
        trip.name = body.name.strip()[:200]
    if body.start_date is not None:
        trip.start_date = body.start_date or None
    if body.end_date is not None:
        trip.end_date = body.end_date or None
    if body.notes is not None:
        trip.notes = body.notes.strip() or None     # same as the web form (_save_trip_fields)
    if body.theme is not None:
        from app import themes, trip_themes
        if body.theme and not themes.is_known(body.theme):
            raise HTTPException(422, f"theme: unknown theme {body.theme!r}; see GET /themes")
        trip.theme = body.theme or None
        trip_themes.forget()
    if body.cancelled is not None:
        # D-269: like deleting, only the owner (an admin for an ownerless trip).
        from app.trips import cancelling
        if not scope.can_manage_trip(session, user, trip):
            raise HTTPException(403, "only the trip's owner can cancel or restore it")
        if body.cancelled:
            cancelling.cancel_trip(trip, by=user.id, reason=body.cancel_reason)
        else:
            cancelling.restore_trip(trip)
    session.commit()
    if (trip.start_date, trip.end_date) != dates_before:
        # Re-dated: it may now cover captures waiting for a trip (YONDER-222).
        from app.trips.routes import _recheck_waiting
        _recheck_waiting(session, trip, user)
    session.refresh(trip)
    return _trip_summary(session, trip, user)


@router.post("/trips", response_model=TripSummary, status_code=201)
def api_create_trip(body: TripIn, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """A hand-made trip (YONDER-404), as the web's New trip. Always owned by
    the signed-in caller (D-121; `current_user` is never None), who goes on its
    roster when they have a traveller (§11.2: you're on your own trip)."""
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "a trip needs a name")
    trip = Trip(source="manual", owner_id=user.id, name=name[:200],
                start_date=body.start_date or None, end_date=body.end_date or None,
                notes=(body.notes or "").strip() or None)
    session.add(trip)
    session.flush()
    from app.trips.routes import _link_creator
    _link_creator(session, trip.id, user)
    session.commit()
    from app import household_sharing
    household_sharing.share_new(session, trip)            # if they chose to (D-300)
    if trip.start_date or trip.end_date:
        # It may be the trip a waiting capture needs (YONDER-222).
        from app.trips.routes import _recheck_waiting
        _recheck_waiting(session, trip, user)
    session.refresh(trip)
    return _trip_summary(session, trip, user)


def _roster_out(session: Session, trip: Trip, user) -> RosterOut:
    from app.trips import who
    available: list[TravelerChoiceOut] = []
    if scope.can_edit_trip(session, user, trip):
        on = set(who.roster_ids(session, trip.id))
        rest = [t for t in session.query(TravelerIdentity)
                .filter(scope.traveler_filter(session, user)).all() if t.id not in on]
        logins = who.with_login_to_pick(session, [t.id for t in rest], trip.owner_id)
        me = getattr(user, "traveler_id", None)
        home = scope.household_travellers(session, user)
        available = [TravelerChoiceOut(id=t.id, display_name=t.display_name, kind=t.kind,
                                       has_account=t.id in logins, household=t.id in home)
                     for t in sorted(rest, key=lambda t: who.order_key(
                         t.id, t.display_name, logins, me, home))]
    return RosterOut(travelers=_roster_travelers(session, trip.id), available=available)


@router.get("/trips/{trip_id}/travelers", response_model=RosterOut)
def api_trip_roster(trip_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Who's travelling, and who an editor can add (YONDER-404)."""
    trip = scope.require_trip(session, user, trip_id)
    return _roster_out(session, trip, user)


@router.post("/trips/{trip_id}/travelers", response_model=RosterOut)
def api_add_trip_traveler(trip_id: str, body: RosterAddIn,
                          user=Depends(authn.current_user),
                          own_hand: bool = Depends(authn.own_hand),
                          session: Session = Depends(get_session)):
    """Put someone on the trip (YONDER-404), as the web's Who's traveling: an
    existing traveller, or a new guest by name (a D-100 placeholder).
    Idempotent. Needs edit access: a person with an account on the roster can
    edit the trip (D-199). Their preferences count only once they say so
    themself; adding yourself in the app or on the web says so (D-289), and with
    a connected app's token or an API token it doesn't."""
    return roster_add(session, user, trip_id, body, by=user if own_hand else None)


def roster_add(session: Session, user, trip_id: str, body: RosterAddIn, *, by=None) -> RosterOut:
    """`by` is the account whose own hand this is, or None when an assistant is
    adding people: it can't say yes for the user (D-289), so they're asked."""
    trip = scope.require_trip(session, user, trip_id, edit=True)
    from app.trips import who
    name = (body.name or "").strip()
    if (body.traveler_id is None) == (not name):
        raise HTTPException(422, "send traveler_id or name, not both")
    if body.traveler_id is not None:
        ident = session.get(TravelerIdentity, body.traveler_id)
        visible = scope.visible_traveler_ids(session, user)
        if ident is None or (visible is not None and ident.id not in visible):
            # Someone else's person is as missing as a wrong id (D-265).
            raise HTTPException(404, "traveller not found")
        who.add_to_roster(session, trip.id, ident, by=by)
    else:
        who.quick_add_guest(session, trip.id, name[:128], user, by=by)
    session.commit()
    return _roster_out(session, trip, user)


@router.delete("/trips/{trip_id}/travelers/{traveler_id}", status_code=204)
def api_remove_trip_traveler(trip_id: str, traveler_id: int,
                             user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Take someone off the trip and off its activities' tags (YONDER-404).
    Idempotent. Needs edit access, as on the web (YONDER-293)."""
    trip = scope.require_trip(session, user, trip_id, edit=True)
    from app.trips import who
    if who.remove_from_roster(session, trip.id, traveler_id):
        session.commit()
    return Response(status_code=204)


class MyTripPreferencesOut(BaseModel):
    answer: str | None = Field(None, description='"yes", "no", or null: not answered yet, so ask.')
    answered_at: Instant = None


class MyTripPreferencesIn(BaseModel):
    include: bool = Field(description="true = my preferences count on this trip.")


def _my_answer(session: Session, user, trip_id: str) -> MyTripPreferencesOut:
    from app.trips import who
    from app.trips.routes import _traveler_of
    mine = who.my_answer(session, trip_id, _traveler_of(session, user))
    if mine is None:
        raise HTTPException(404, "you aren't travelling on this trip")
    return MyTripPreferencesOut(answer=mine["answer"], answered_at=mine["at"])


@router.get("/trips/{trip_id}/my-preferences", response_model=MyTripPreferencesOut)
def api_my_trip_preferences(trip_id: str, user=Depends(authn.current_user),
                            session: Session = Depends(get_session)):
    """Whether the caller agreed that their preferences count on this trip
    (D-289). Only ever their own answer: to everyone else, a no and no answer
    both read as `not_included`. 404 when they aren't travelling on it."""
    trip = scope.require_trip(session, user, trip_id)
    return _my_answer(session, user, trip.id)


@router.put("/trips/{trip_id}/my-preferences", response_model=MyTripPreferencesOut)
def api_answer_my_trip_preferences(trip_id: str, body: MyTripPreferencesIn,
                                   user=Depends(authn.first_party_user),
                                   session: Session = Depends(get_session)):
    """The caller's own yes or no (D-289), which they can change at any time.
    There is no way to answer for someone else, and no MCP tool for it: 403 for
    a connected app's token or an API token. Only the person says yes."""
    from app.trips import who
    trip = scope.require_trip(session, user, trip_id)
    if not who.answer(session, trip.id, user, body.include):
        raise HTTPException(404, "you aren't travelling on this trip")
    session.commit()
    return _my_answer(session, user, trip.id)


# --------------------------------------------------------------------- trip delete, shares, owner (5.1)
# YONDER-409: some people never sign in to the web, so the apps delete a trip,
# share it and give an ownerless trip its owner. The rules are the web's
# (share_trip, unshare_trip, assign_owner, delete_trip); there are no MCP tools
# for these (owner, 2026-11-25: too risky for an agent). A stranger always gets
# 404, so a trip's existence never leaks.
class ShareOut(BaseModel):
    user_id: str
    username: str
    via_household: bool = Field(False, description=(
        "On `shares`: they view it because the owner shares new trips with their household, "
        "which ends when either leaves (SPEC-16 §4). Only the owner and the household are "
        "told. Sharing with them yourself makes it an ordinary share."))
    waiting: bool = Field(False, description=(
        "With `via_household`: they can't view it yet, because a manager has to confirm them "
        "or the owner in the household first (on the web)."))
    household: bool = Field(False, description="On `choices`, listed first: in your household.")


class ShareRequestOut(BaseModel):
    id: str
    who: str = Field(description="The username or email you typed. It waits until it expires, "
                                 "whether or not it matches an account.")
    expires_at: datetime


class TripSharesOut(BaseModel):
    can_share: bool = Field(description="Whether you may add or remove shares.")
    owner: str | None = Field(None, description=(
        "The owner's username; null when ownerless. On a linked trip (`hosted_on`) it is words "
        "to show, not a username: the owner is on the other server."))
    shares: list[ShareOut] = Field(description="View-only shares (D-122).")
    travellers: list[ShareOut] = Field(description="Accounts on the roster: full access "
                                                   "already, so never shared.")
    managers: list[ShareOut] = Field([], description="The owner's account is managed by a "
                                                     "household (D-286): its managers, who "
                                                     "can view this trip.")
    choices: list[ShareOut] = Field(description="Who you can share with at once: people you "
                                                "know here (D-285); on an ownerless trip, "
                                                "every active account, for its admin. Empty "
                                                "unless `can_share`.")
    requests: list[ShareRequestOut] = Field([], description="Requests still waiting (D-285); "
                                                            "empty unless `can_share`.")


class ShareIn(BaseModel):
    user_id: str


class ShareRequestIn(BaseModel):
    who: str = Field(description="An exact username or email.")


class IncomingShareRequestOut(BaseModel):
    id: str
    from_username: str
    trip_name: str
    start_date: str | None = None
    end_date: str | None = None
    expires_at: datetime


class OwnerIn(BaseModel):
    user_id: str


def _shares_out(session: Session, trip, user) -> TripSharesOut:
    """The web's Sharing panel (`_sharing_context`) for the apps. The web has none for a
    linked trip. The apps already released open theirs, so it has to be right for one
    (SPEC-14 §6.2): `owner_id` there is the person who joined, not the owner."""
    from app import demo, household_sharing, linked_trips, trip_sharing
    from app.models import TripMember, TripTraveler
    through = household_sharing.marked(session, user, trip)
    waiting = household_sharing.waiting(session, trip)
    home = {uid for uid, _ in scope.household_people(session, user)}
    members = (session.query(User).join(TripMember, TripMember.user_id == User.id)
               .filter(TripMember.trip_id == trip.id).order_by(User.username).all())
    roster = session.query(TripTraveler.traveler_id).filter(TripTraveler.trip_id == trip.id,
                                                            scope.open_roster())
    travellers = session.query(User).filter(User.traveler_id.in_(roster)).all()
    linked = scope.is_linked(trip)
    if linked:
        # Never null: the apps take that for an ownerless trip, and offer an admin to
        # give it an owner or delete it.
        owner_name = linked_trips.whose(session, trip)
    else:
        owner = session.get(User, trip.owner_id) if trip.owner_id else None
        owner_name = owner.username if owner else None
    can_share = scope.can_share_trip(user, trip) and not demo.read_only()

    def out(users, **more):
        return [ShareOut(user_id=u.id, username=u.username,
                         **{k: u.id in ids for k, ids in more.items()}) for u in users]

    return TripSharesOut(
        can_share=can_share, owner=owner_name,
        shares=out([u for u in members if u.id in through or u.id not in waiting],
                   via_household=through, waiting=waiting), travellers=out(travellers),
        # Whoever manages the account of the person who joined doesn't see a linked trip.
        managers=[] if linked else out(scope.managers_of(session, trip.owner_id)),
        choices=(out(trip_sharing.choices(session, user, trip), household=home)
                 if can_share else []),
        requests=[ShareRequestOut(id=r.id, who=r.typed, expires_at=r.expires_at)
                  for r in trip_sharing.waiting(session, trip)] if can_share else [])


def _require_manager(session: Session, user, trip_id: str, what: str):
    trip = scope.require_trip(session, user, trip_id)
    if not scope.can_share_trip(user, trip):
        raise HTTPException(status_code=403, detail=f"Only the trip's owner can {what}.")
    return trip


@router.get("/trips/{trip_id}/shares", response_model=TripSharesOut)
def api_trip_shares(trip_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Who can see this trip (YONDER-409): its view-only shares, the accounts
    travelling on it, and (for the owner) who it can be shared with. Anyone who
    can see the trip can read this, as on the web."""
    trip = scope.require_trip(session, user, trip_id)
    return _shares_out(session, trip, user)


@router.post("/trips/{trip_id}/shares", response_model=TripSharesOut, status_code=201)
def api_share_trip(trip_id: str, body: ShareIn, user=Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """Share the trip, view-only (D-122), with one of `choices`. Owner only, or
    an admin for an ownerless trip (D-211). Sharing with the owner, a traveller
    or someone already shared is a no-op. Anyone else is 422, the same whether or
    not the id is an account's (D-285): ask them with `share-requests`."""
    from app import trip_sharing
    trip = _require_manager(session, user, trip_id, "share it")
    if not trip_sharing.share(session, user, trip, body.user_id):
        raise HTTPException(status_code=422, detail="user_id: pick one of `choices`")
    return _shares_out(session, trip, user)


@router.post("/trips/{trip_id}/share-requests", response_model=TripSharesOut, status_code=201)
def api_request_share(trip_id: str, body: ShareRequestIn, user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """Ask someone who isn't in `choices` to view the trip, by exact username or
    email (D-285). They accept or decline in Run·dere. The answer is the same
    whether or not they have an account, and a declined request keeps waiting."""
    from app import trip_sharing
    trip = _require_manager(session, user, trip_id, "share it")
    try:
        trip_sharing.request(session, user, trip, body.who)
    except trip_sharing.Refused as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    return _shares_out(session, trip, user)


@router.delete("/trips/{trip_id}/share-requests/{request_id}", status_code=204)
def api_cancel_share_request(trip_id: str, request_id: str, user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Take a share request back (D-285). Idempotent."""
    from app import trip_sharing
    trip = _require_manager(session, user, trip_id, "change sharing")
    trip_sharing.cancel(session, trip, request_id)
    return Response(status_code=204)


@router.get("/share-requests", response_model=list[IncomingShareRequestOut])
def api_share_requests(user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    """Trips other people ask to share with you, to view (D-285)."""
    from app import trip_sharing
    return [IncomingShareRequestOut(**r) for r in trip_sharing.incoming(session, user)]


@router.post("/share-requests/{request_id}/accept", response_model=TripSummary)
def api_accept_share_request(request_id: str, user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Start viewing the trip (D-285). Safe to send again. 404 when the request
    was taken back, has expired or isn't yours."""
    from app import trip_sharing
    trip_id = trip_sharing.accept(session, user, request_id)
    if trip_id is None:
        raise HTTPException(status_code=404, detail="share request not found")
    return _trip_summary(session, scope.require_trip(session, user, trip_id), user)


@router.post("/share-requests/{request_id}/decline", status_code=204)
def api_decline_share_request(request_id: str, user=Depends(authn.current_user),
                              session: Session = Depends(get_session)):
    """Say no (D-285). The person who asked isn't told. Safe to send again."""
    from app import trip_sharing
    if not trip_sharing.decline(session, user, request_id):
        raise HTTPException(status_code=404, detail="share request not found")
    return Response(status_code=204)


@router.delete("/trips/{trip_id}/shares/{user_id}", status_code=204)
def api_unshare_trip(trip_id: str, user_id: str, user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Remove one view-only share. Owner only, or an admin for an ownerless
    trip (D-211). Idempotent."""
    from app.models import TripMember
    trip = _require_manager(session, user, trip_id, "change sharing")
    session.query(TripMember).filter_by(trip_id=trip.id, user_id=user_id).delete()
    session.commit()
    return Response(status_code=204)


@router.delete("/trips/{trip_id}/household-shares", status_code=204)
def api_unshare_household(trip_id: str, user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Take this trip back from your household, for good (SPEC-16 §4). Removes the
    shares marked `via_household`; those you made yourself stay. Owner only. Idempotent."""
    from app import household_sharing
    trip = _require_manager(session, user, trip_id, "change sharing")
    household_sharing.off_for_trip(session, trip)
    return Response(status_code=204)


# ------------------------------------------------- people on other servers (SPEC-14 §5.3)
class TripLinkOut(BaseModel):
    id: str
    name: str = Field(description="What the trip's owner called them.")
    role: str = Field(description="`viewer`, or `traveller`: someone on the roster. Both only "
                                  "read for now.")
    details: bool = Field(description="Whether their copy has item notes and booking "
                                      "references. Always true for a traveller.")
    traveler_id: int | None = None
    expires_at: datetime | None = Field(None, description="When an unused invitation stops "
                                                          "working; null once joined.")
    joined_at: datetime | None = None
    last_seen_at: datetime | None = Field(None, description="To the hour.")
    paused: bool = Field(False, description="True: it was made without a second step, so it waits "
                                            "until the person says on the web, under Account › Who "
                                            "can reach your trips, that it was them.")
    guest_name: str | None = Field(None, description="What their server calls them. Unchecked "
                                                     "text from another server.")
    guest_server: str | None = Field(None, description="Where their server says it is. "
                                                       "Unchecked: don't open or fetch it.")


class LinkTravellerOut(BaseModel):
    id: int
    name: str


class TripLinksOut(BaseModel):
    hosting: bool = Field(description="False: this server doesn't share trips with others now, "
                                      "so nobody can be invited and these links don't work.")
    can_email: bool = Field(description="Whether `email` works on an invitation.")
    links: list[TripLinkOut] = Field(description="People who joined, and invitations that can "
                                                 "still be used.")
    travellers: list[LinkTravellerOut] = Field(description="Who a traveller's invitation can be "
                                                           "for: on the roster, with no account "
                                                           "here and no link yet.")


class TripLinkIn(BaseModel):
    role: str = Field(description="`viewer` or `traveller`.")
    name: str | None = Field(None, description="Their name. Needed for a viewer, and for a "
                                               "traveller who isn't on the roster yet.")
    traveler_id: int | None = Field(None, description="For a traveller: one of `travellers`.")
    details: bool = Field(False, description="For a viewer: send item notes and booking "
                                             "references too. Names, addresses, and a drive's "
                                             "stops and distance are sent either way, even if "
                                             "filled in from a source link.")
    email: str | None = Field(None, description="Also email them the link. Not stored.")
    same_person: bool = Field(False, description="Yes, this is the person of that name who was "
                                                 "on the trip before and is on its costs or "
                                                 "changes. Without it that is a 422: ask first.")


class TripLinkMadeOut(BaseModel):
    link: TripLinkOut
    url: str = Field(description="The invitation. Shown once: it can't be read again.")
    emailed: bool | None = Field(None, description="Null when no email was asked for.")


class TripLinkPatch(BaseModel):
    details: bool


def _link_out(link, paused: bool = False) -> TripLinkOut:
    joined = link.joined_at is not None
    return TripLinkOut(id=link.id, name=link.name, role=link.role, details=link.details,
                       paused=paused, traveler_id=link.traveler_id,
                       expires_at=None if joined else link.code_expires_at,
                       joined_at=link.joined_at, last_seen_at=link.last_seen_at,
                       guest_name=link.guest_name, guest_server=link.guest_server)


@router.get("/trips/{trip_id}/links", response_model=TripLinksOut)
def api_trip_links(trip_id: str, user=Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """The people on other Run·dere servers this trip is shared with (SPEC-14).
    Owner only, or an admin for an ownerless trip (D-211): unlike `shares`, others
    on the trip can't read this."""
    from app import trip_links
    from app.email import email_configured
    trip = _require_manager(session, user, trip_id, "see this")
    on = trip_links.hosting()
    return TripLinksOut(hosting=on, can_email=on and email_configured(),
                        links=[_link_out(r, trip_links.paused(session, r, trip))
                               for r in trip_links.listing(session, trip)],
                        travellers=[LinkTravellerOut(id=t.id, name=t.display_name)
                                    for t in trip_links.travellers(session, trip)] if on else [])


@router.post("/trips/{trip_id}/links", response_model=TripLinkMadeOut, status_code=201,
             dependencies=[Depends(authn.refuse_connected_apps)])
def api_invite_link(trip_id: str, body: TripLinkIn, response: Response,
                    user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Invite someone on another server. The answer holds the link once. Inviting the
    same person again replaces their unused invitation. Tell the owner that what
    reaches the other server can't be called back. Capability `trip_invites`. 403 for
    the token of a connected assistant or third-party app."""
    from app import trip_links
    trip = _require_manager(session, user, trip_id, "share it")
    try:
        to = trip_links.check_email(user, body.email or "")
        link, code = trip_links.invite(session, user, trip, role=body.role, name=body.name,
                                       traveler_id=body.traveler_id, details=body.details,
                                       same=body.same_person)
    except trip_links.Refused as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    response.headers["Cache-Control"] = "no-store"
    return TripLinkMadeOut(link=_link_out(link), url=trip_links.url(code),
                           emailed=trip_links.send(session, to, trip, link, code) if to else None)


@router.patch("/trips/{trip_id}/links/{link_id}", response_model=TripLinksOut,
              dependencies=[Depends(authn.refuse_connected_apps)])
def api_change_link(trip_id: str, link_id: str, body: TripLinkPatch,
                    user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Send a viewer item notes and booking references, or stop. Stopping takes them
    out of the copy at its next refresh. 404 for a traveller's link, which always has
    them."""
    from app import trip_links
    trip = _require_manager(session, user, trip_id, "change sharing")
    if not trip_links.set_details(session, trip, link_id, body.details):
        raise HTTPException(status_code=404, detail="link not found")
    return api_trip_links(trip_id, user, session)


@router.delete("/trips/{trip_id}/links/{link_id}", status_code=204)
def api_remove_link(trip_id: str, link_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Cancel an invitation or remove a link; the other server deletes its copy the
    next time it asks. A traveller stays on the roster. Idempotent."""
    from app import trip_links
    trip = _require_manager(session, user, trip_id, "change sharing")
    trip_links.remove(session, user, trip, link_id)
    return Response(status_code=204)


@router.put("/trips/{trip_id}/owner", response_model=TripSummary)
def api_assign_trip_owner(trip_id: str, body: OwnerIn, user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Give an ownerless trip its owner, as the web does (admin only,
    YONDER-165). Changing an existing owner isn't offered: 409."""
    trip = scope.require_trip(session, user, trip_id)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only an admin can assign a trip's owner.")
    from app import trip_links, trip_sharing
    from app.trips import who
    if trip_links.lock(session, trip.id):
        session.refresh(trip)            # another admin may have been first
    if trip.owner_id is not None:
        raise HTTPException(status_code=409, detail="This trip already has an owner.")
    target = session.get(User, body.user_id)
    if target is None or not target.is_active:
        raise HTTPException(status_code=422, detail="user_id: pick an active user")
    trip.owner_id = target.id
    trip_sharing.drop_for_trip(session, trip.id)
    trip_links.owner_changed(session, trip.id)
    who.owner_given(session, target.id)
    session.commit()
    log.info("trip %s assigned to owner %s by admin %s", trip.id, target.username,
             user.username)
    return _trip_summary(session, trip, user)


@router.delete("/trips/{trip_id}", status_code=204)
def api_delete_trip(trip_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Delete a trip and everything that exists only for it, as the web does
    (app/trips/purge.py): captures and journal entries are kept and unlinked
    (house rule 3; D-15/D-196 keep a capture for its trip's life plus 12
    months). Owner only, or an admin for an ownerless trip (D-211); someone
    travelling on it can't delete it from the apps."""
    from app.trips.purge import purge_trip
    trip = _require_manager(session, user, trip_id, "delete it")
    purge_trip(session, trip)
    session.commit()
    log.info("trip %s deleted over the API by %s", trip_id, user.username)
    return Response(status_code=204)


def _activity_type_or_400(atype: str):
    from app.trips import types as at
    t = at.get_type(atype)
    if t.key != atype:
        raise HTTPException(400, f"unknown activity type {atype!r}")
    return t


def _take_times(atype: str, values: dict, starts_at: str | None):
    """Pop the firm time keys out of incoming values for a proposal (D-253):
    returns (start, end) and leaves `values` without them."""
    start = values.pop("when", None) or starts_at or None
    end = values.pop("endWhen", None) or None
    return start, end


def _propose_or_400(a: TripActivity, start: str, end: str | None, user) -> None:
    from app.trips import proposals
    try:
        proposals.propose(a, start, end, by=getattr(user, "id", None))
    except proposals.NotAllowed as err:
        raise HTTPException(409, str(err)) from None
    except ValueError as err:
        raise HTTPException(400, str(err)) from None


def _through_host(session: Session, user, trip_id: str) -> bool:
    """SPEC-14 §9: a traveller's change to a trip on another server goes to that server
    (app/linked_edits.py). Each route here that changes an item asks this first; one that
    doesn't refuses, because can_edit_trip is False for a copy."""
    return scope.edits_through_host(session, user, session.get(Trip, trip_id))


def _on_the_host(session: Session, user, trip_id: str, activity_id: str | None = None,
                 **change) -> TripActivity:
    """The item as the copy has it once the host made the change."""
    from app import linked_edits
    try:
        done = linked_edits.send(session, user, trip_id, linked_edits.Change(**change),
                                 activity_id)
    except linked_edits.NotSaved as why:
        raise HTTPException(why.status, str(why)) from None
    return session.get(TripActivity, done, populate_existing=True)


def _linked_out(session: Session, a: TripActivity) -> ActivityOut:
    from app.trips import who
    return _editor_out(session, a, who.activity_map(session, [a.id]).get(a.id, []))


@router.post("/trips/{trip_id}/activities", response_model=ActivityOut, status_code=201)
def api_add_activity(trip_id: str, body: ActivityIn,
                     user=Depends(authn.current_user), session: Session = Depends(get_session)):
    if _through_host(session, user, trip_id):
        t, raw, proposed = _activity_type_or_400(body.type), dict(body.values or {}), None
        if body.propose:
            start, end = _take_times(t.key, raw, body.starts_at)
            proposed = (start, end) if start else None
        elif body.starts_at and not raw.get("when"):
            raw["when"] = body.starts_at
        return _linked_out(session, _on_the_host(
            session, user, trip_id, action="add", kind=t.key, values=raw, proposed=proposed,
            travelers=body.traveler_ids))
    trip = scope.require_trip(session, user, trip_id, edit=True)
    t = _activity_type_or_400(body.type)
    from app.trips.enrich import prepare_activity
    raw = dict(body.values or {})
    start = end = None
    if body.propose:
        # D-253: the times are a suggestion; the item lands with no firm date.
        start, end = _take_times(t.key, raw, body.starts_at)
    values, geo = prepare_activity(t.key, raw, session=session, trip_id=trip.id)
    a = TripActivity(trip_id=trip.id, type=t.key, values=values, geo=geo,
                     starts_at="" if body.propose else (body.starts_at or values.get("when") or ""))
    if start:
        _propose_or_400(a, start, end, user)
    session.add(a)
    session.flush()
    tagged = _set_activity_travelers(session, a, body.traveler_ids or [])
    session.commit()
    session.refresh(a)
    return _editor_out(session, a, tagged)


class ItemToTimelineIn(BaseModel):
    """Add a Discover item to the timeline (4.5). The activity is built from the
    item (name, address, map link, website, what to get); give the time."""
    starts_at: str | None = None           # YYYY-MM-DDTHH:MM local; defaults to the event's date
    traveler_ids: list[int] | None = None  # None/[] = everyone on the trip
    notes: str | None = None               # replaces the notes built from the item
    propose: bool = False                  # D-253: the time (given or the event's) is proposed


def add_item_to_timeline(session: Session, user, trip_id: str, item_id: str,
                         body: ItemToTimelineIn) -> ActivityOut:
    """Create the timeline activity a Discover item describes and link the two."""
    from app.models import DiscoveryItem
    from discover import items as discovery_items
    trip = scope.require_trip(session, user, trip_id, edit=True)
    item = session.get(DiscoveryItem, item_id)
    if item is None or item.trip_id != trip.id or item.user_id != user.id:
        raise HTTPException(404, "no such Discover item on this trip")
    if item.activity_id and session.get(TripActivity, item.activity_id) is not None:
        raise HTTPException(409, "this item is already on the timeline "
                                 f"(activity {item.activity_id})")
    atype, values = discovery_items.activity_for(item)
    if body.starts_at:
        values["when"] = body.starts_at
    if body.notes is not None:
        values["notes"] = body.notes
    t = _activity_type_or_400(atype)
    start = end = None
    if body.propose:
        start, end = _take_times(t.key, values, None)
    from app.trips.enrich import prepare_activity
    values, geo = prepare_activity(t.key, {k: v for k, v in values.items() if v},
                                   session=session, trip_id=trip.id)
    a = TripActivity(trip_id=trip.id, type=t.key, values=values, geo=geo,
                     starts_at=values.get("when") or "")
    if start:
        _propose_or_400(a, start, end, user)
    session.add(a)
    session.flush()
    tagged = _set_activity_travelers(session, a, body.traveler_ids or [])
    item.activity_id = a.id
    session.commit()
    session.refresh(a)
    return _editor_out(session, a, tagged)


# --------------------------------------------------------------------------- Discovery runs (YONDER-238)
# The web Discover button's launch and progress, for the app. Same gate as the
# web: any trip the caller can SEE (a view-only sharer researches for
# themselves — findings are per person, 4.1), refused once the trip has ended.
def _discovery_status(session: Session, trip: Trip, user) -> DiscoveryStatusOut:
    from app.trips import discovery_jobs as dj
    from discover.runner import TRIP_ENDED_MESSAGE, trip_has_ended
    live = dj.running_run(session, trip.id, user.id)       # also settles an orphan
    last = (session.query(DiscoveryRun)
            .filter(DiscoveryRun.trip_id == trip.id, DiscoveryRun.user_id == user.id)
            .order_by(DiscoveryRun.started_at.desc()).first())
    ended = trip_has_ended(trip)
    out = DiscoveryStatusOut(ended=ended, ended_message=TRIP_ENDED_MESSAGE if ended else None)
    if last is not None:
        out.last_status = last.status
        out.last_started_at = _utc(last.started_at)
        out.last_finished_at = _utc(last.finished_at)
        out.last_topic = (last.params or {}).get("topic")
        out.last_place_key = (last.params or {}).get("place_key")
    if live is not None:
        out.running = True
        out.phase = live.phase or "starting"
        out.done, out.total = live.done or 0, live.total or 0
        out.pct = int(100 * out.done / out.total) if out.total else 0
    return out


@router.post("/trips/{trip_id}/discover", response_model=DiscoveryStatusOut,
             status_code=202)
def api_run_discovery(trip_id: str, body: DiscoverIn | None = None,
                      user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """Start the caller's Discovery run (in the background) and return its
    status to poll. No body: the whole suite. `topic` (+ `place_key`): just
    that — e.g. the weather, or the weather for one city — without redoing
    the rest. Already running: that run's status, no second run. An ended
    trip: 409 with the reason (D-157)."""
    from app.trips.routes import discovery_topics, start_discovery
    from discover.runner import TRIP_ENDED_MESSAGE
    # Edit access, like the web's Run button: a view-only share (D-122/D-199)
    # can't start runs on someone else's trip.
    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    topic = ((body.topic if body else None) or "").strip() or None
    place_key = ((body.place_key if body else None) or "").strip() or None
    if place_key and not topic:
        raise HTTPException(400, "place_key needs a topic")
    if topic and topic not in discovery_topics():
        raise HTTPException(400, f"unknown topic {topic!r}")
    if not start_discovery(session, trip, user, topic=topic, place_key=place_key):
        raise HTTPException(status_code=409, detail=TRIP_ENDED_MESSAGE)
    return _discovery_status(session, trip, user)


def _discovery_places_out(session: Session, trip: Trip, user) -> DiscoveryPlacesOut:
    from app.trips.routes import discovery_places
    found = discovery_places(session, trip, user.id)
    return DiscoveryPlacesOut(
        places=[DiscoveryPlaceOut(**p) for p in found["places"]],
        countries=list(found["countries"] or []),
        dropped=[str(d.get("raw") if isinstance(d, dict) else d) for d in (found["dropped"] or [])])


@router.get("/trips/{trip_id}/discover/places", response_model=DiscoveryPlacesOut)
def api_discovery_places(trip_id: str, user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """The places the caller's Discovery would research on this trip (Refine
    Discovery, YONDER-264): derived from the trip's own activities, with home and
    the caller's own exclusions marked. Check this, exclude what you don't want,
    then start a run."""
    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    return _discovery_places_out(session, trip, user)


@router.put("/trips/{trip_id}/discover/places/{place_key}", response_model=DiscoveryPlacesOut)
def api_set_discovery_place(trip_id: str, place_key: str, body: DiscoveryPlaceIn,
                            user=Depends(authn.current_user),
                            session: Session = Depends(get_session)):
    """Exclude (`excluded: true`) or include again one place for the caller's
    Discovery on this trip. Idempotent. Only a place the trip actually has (404
    otherwise). Excluding drops that place's draft findings. Returns the list."""
    from app.trips.routes import discovery_places, set_place_excluded
    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    keys = {p["key"] for p in discovery_places(session, trip, user.id)["places"]}
    if place_key not in keys:
        raise HTTPException(404, "no such place on this trip")
    set_place_excluded(session, trip.id, user.id, place_key, body.excluded)
    return _discovery_places_out(session, trip, user)


@router.get("/trips/{trip_id}/discover/status", response_model=DiscoveryStatusOut)
def api_discovery_status(trip_id: str, user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """Poll the caller's run. When `running` turns false, reload the trip."""
    trip = scope.require_trip(session, user, trip_id, own=True)
    return _discovery_status(session, trip, user)


@router.post("/trips/{trip_id}/discovery-items/{item_id}/timeline",
             response_model=ActivityOut, status_code=201)
def api_item_to_timeline(trip_id: str, item_id: str, body: ItemToTimelineIn,
                         user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """Put a Discover place/event/activity on the timeline, filled in from the item."""
    return add_item_to_timeline(session, user, trip_id, item_id, body)


@router.patch("/trips/{trip_id}/activities/{activity_id}", response_model=ActivityOut)
def api_update_activity(trip_id: str, activity_id: str, body: ActivityPatch,
                        user=Depends(authn.current_user), session: Session = Depends(get_session)):
    if _through_host(session, user, trip_id):
        return _linked_out(session, _change_on_the_host(session, user, trip_id, activity_id, body))
    scope.require_trip(session, user, trip_id, edit=True)
    a = session.get(TripActivity, activity_id)
    if a is None or a.trip_id != trip_id:
        raise HTTPException(404, "activity not found")
    old_type = a.type
    if body.type is not None:
        a.type = _activity_type_or_400(body.type).key
    start = end = None
    new_values = dict(body.values) if body.values is not None else None
    if body.propose:
        # D-253: any time sent becomes a proposal; the firm times stay exactly
        # as they were (values are replaced whole, so carry them across).
        start, end = _take_times(a.type, new_values if new_values is not None else {},
                                 body.starts_at)
        if new_values is not None:
            firm = {k: (a.values or {}).get(k) for k in ("when", "endWhen")}
            new_values.update({k: v for k, v in firm.items() if v})
    if new_values is not None or a.type != old_type:
        from app.trips.enrich import prepare_activity
        a.values, a.geo = prepare_activity(
            a.type, new_values if new_values is not None else dict(a.values or {}),
            old_geo=a.geo if a.type == old_type else None,
            session=session, trip_id=trip_id, activity_id=a.id)
    if body.propose:
        if start:
            _propose_or_400(a, start, end, user)
    elif body.starts_at is not None:
        a.starts_at = body.starts_at or ""
    elif body.values is not None:
        a.starts_at = (a.values or {}).get("when") or a.starts_at
    if body.cancelled is not None:
        from app.trips import proposals
        try:
            if body.cancelled:
                proposals.cancel(a, by=user.id, reason=body.cancel_reason)
            else:
                proposals.restore(a)
        except proposals.NotAllowed as err:
            raise HTTPException(409, str(err)) from None
    from app.trips import who
    tagged = (_set_activity_travelers(session, a, body.traveler_ids)
              if body.traveler_ids is not None
              else who.activity_map(session, [a.id]).get(a.id, []))
    session.commit()
    session.refresh(a)
    return _editor_out(session, a, tagged)


def _change_on_the_host(session: Session, user, trip_id: str, activity_id: str,
                        body: ActivityPatch) -> TripActivity:
    a = session.get(TripActivity, activity_id)
    if a is None or a.trip_id != trip_id:
        raise HTTPException(404, "activity not found")
    kind = _activity_type_or_400(body.type).key if body.type is not None else a.type
    values, proposed = dict(body.values) if body.values is not None else None, None
    if body.propose:
        start, end = _take_times(kind, values if values is not None else {}, body.starts_at)
        proposed = (start, end) if start else None
        if values is not None:
            values |= {k: v for k in ("when", "endWhen") if (v := (a.values or {}).get(k))}
    elif body.starts_at is not None:
        values = {**(values if values is not None else a.values or {}), "when": body.starts_at}
    return _on_the_host(session, user, trip_id, activity_id, kind=kind, values=values,
                        proposed=proposed, travelers=body.traveler_ids,
                        cancelled=body.cancelled, reason=body.cancel_reason)


@router.delete("/trips/{trip_id}/activities/{activity_id}", status_code=204)
def api_delete_activity(trip_id: str, activity_id: str,
                        user=Depends(authn.current_user), session: Session = Depends(get_session)):
    scope.require_trip(session, user, trip_id, edit=True)
    a = session.get(TripActivity, activity_id)
    if a is not None and a.trip_id == trip_id:
        from app.trips import who
        who.clear_activity(session, a.id)
        from discover import items as discovery_items
        discovery_items.unlink_activity(session, a.id)
        from app import expenses as expenses_svc
        expenses_svc.unlink_activity(session, a.id)   # SPEC-10: keep the expense, unlinked
        places_svc.unlink_activity(session, a.id)     # D-212: the place is off that trip
        session.delete(a)
        session.commit()
    return None


# --------------------------------------------------------------------------- proposals (D-253)
# SPEC-8 §16.3/§16.5, capability timeline_proposals. Every step needs edit
# access (a viewer or a demo server gets 403, a stranger 404); the logic lives
# in app/trips/proposals.py so the web and MCP move and lock the same way.
class ProposalIn(BaseModel):
    """Either an exact time (`start`, optional `end`; the apps snap to 30
    minutes) or a placement (`day`, plus `after_id` or `before_id`), which the
    server turns into a time: an hour after or before that item, or your day
    start on an empty day. Without `end` the duration is kept."""
    start: str | None = Field(None, description="YYYY-MM-DDTHH:MM local (or YYYY-MM-DD).")
    end: str | None = None
    day: str | None = Field(None, description="YYYY-MM-DD: drop onto this day.")
    after_id: str | None = None
    before_id: str | None = None
    # D-261 (capability day_view): a day view's move. 409 unless the new start
    # is on the day the item is shown on now; the day view never changes days.
    same_day: bool = False


class ProposalOut(BaseModel):
    id: str
    plan_status: str
    counts: bool
    starts_at: str | None = None              # firm
    proposed_starts_at: str | None = None
    proposed_ends_at: str | None = None
    outcome: str | None = None                # DELETE only: discarded | unscheduled


class LockAllIn(BaseModel):
    ids: list[str] | None = None              # only these (an undo, "lock this day"); omit = all


class LockAllOut(BaseModel):
    locked: int
    ids: list[str]


def _proposal_target(session: Session, user, trip_id: str, activity_id: str):
    scope.require_trip(session, user, trip_id, edit=not _through_host(session, user, trip_id))
    a = session.get(TripActivity, activity_id)
    if a is None or a.trip_id != trip_id:
        raise HTTPException(404, "activity not found")
    return a


def _same_trip(session: Session, trip_id: str, aid: str | None):
    """A placement neighbour: only an item on this same trip (never leak or
    use another trip's times), else 400."""
    if not aid:
        return None
    n = session.get(TripActivity, aid)
    if n is None or n.trip_id != trip_id:
        raise HTTPException(400, "after_id/before_id: not an item on this trip")
    return n


def _proposal_out(a: TripActivity, outcome: str | None = None) -> ProposalOut:
    from app.trips import proposals
    return ProposalOut(id=a.id, plan_status=proposals.plan_status(a),
                       counts=proposals.counts(a), starts_at=a.starts_at or None,
                       proposed_starts_at=a.proposed_start, proposed_ends_at=a.proposed_end,
                       outcome=outcome)


def _step_or_409(fn):
    from app.trips import proposals
    try:
        return fn()
    except proposals.NotAllowed as err:
        raise HTTPException(409, str(err)) from None
    except ValueError as err:
        raise HTTPException(400, str(err)) from None


@router.put("/trips/{trip_id}/activities/{activity_id}/proposal", response_model=ProposalOut)
def api_propose(trip_id: str, activity_id: str, body: ProposalIn,
                user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Move an item: writes only its proposed times (D-253). A firm item keeps
    counting at its firm time until it's locked. A Note can't be moved (409)."""
    from app.trips import proposals
    a = _proposal_target(session, user, trip_id, activity_id)
    if body.start:
        start, end = body.start, body.end
    elif body.day:
        if body.after_id and body.before_id:
            raise HTTPException(400, "give after_id or before_id, not both")
        after = _same_trip(session, trip_id, body.after_id)
        before = _same_trip(session, trip_id, body.before_id)
        start = _step_or_409(lambda: proposals.place(
            body.day, after=after, before=before,
            day_start=getattr(session.get(User, user.id), "day_start_time", None)
            if getattr(user, "id", None) else None))
        end = None
    else:
        raise HTTPException(400, "give start, or day (with after_id or before_id)")
    if body.same_day:
        _step_or_409(lambda: proposals.keep_day(a, start))
    if _through_host(session, user, trip_id):
        return _proposal_out(_on_the_host(session, user, trip_id, activity_id,
                                          proposed=(start, end)))
    _step_or_409(lambda: proposals.propose(a, start, end, by=getattr(user, "id", None)))
    session.commit()
    return _proposal_out(a)


@router.delete("/trips/{trip_id}/activities/{activity_id}/proposal", response_model=ProposalOut)
def api_withdraw_proposal(trip_id: str, activity_id: str, unlock: bool = False,
                          user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Discard a firm item's proposal (the booking stays), or move a pure
    proposal to Unscheduled. `unlock=true` on a firm item unlocks and then
    unschedules it, in one transaction (§16.3). It never deletes the item."""
    from app.trips import proposals
    a = _proposal_target(session, user, trip_id, activity_id)
    if _through_host(session, user, trip_id):
        a = _on_the_host(session, user, trip_id, activity_id, action="withdraw", unlock=unlock)
        return _proposal_out(a, "discarded" if a.starts_at else "unscheduled")
    outcome = _step_or_409(lambda: proposals.withdraw(a, unlock_first=unlock,
                                                      by=getattr(user, "id", None)))
    session.commit()
    return _proposal_out(a, outcome)


@router.post("/trips/{trip_id}/activities/{activity_id}/unlock", response_model=ProposalOut)
def api_unlock(trip_id: str, activity_id: str, user=Depends(authn.current_user),
               session: Session = Depends(get_session)):
    """Firm to proposed at the same times: the item stops counting towards
    planning but stays on its day. 409 if it's already a proposal or a Note."""
    from app.trips import proposals
    a = _proposal_target(session, user, trip_id, activity_id)
    if _through_host(session, user, trip_id):
        return _proposal_out(_on_the_host(session, user, trip_id, activity_id, action="unlock"))
    _step_or_409(lambda: proposals.unlock(a, by=getattr(user, "id", None)))
    session.commit()
    return _proposal_out(a)


@router.post("/trips/{trip_id}/activities/{activity_id}/lock", response_model=ProposalOut)
def api_lock(trip_id: str, activity_id: str, user=Depends(authn.current_user),
             session: Session = Depends(get_session)):
    """Lock it in: the proposed times become the firm ones. 409 with nothing proposed."""
    from app.trips import proposals
    a = _proposal_target(session, user, trip_id, activity_id)
    if _through_host(session, user, trip_id):
        return _proposal_out(_on_the_host(session, user, trip_id, activity_id, action="lock"))
    _step_or_409(lambda: proposals.lock(a))
    session.commit()
    return _proposal_out(a)


@router.post("/trips/{trip_id}/lock", response_model=LockAllOut)
def api_lock_all(trip_id: str, body: LockAllIn | None = None,
                 user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Lock every item on the trip that has a proposed time, or just `ids`
    (ids on other trips, or with nothing proposed, are skipped). Unscheduled
    items have no time to lock and stay where they are."""
    from app.trips import proposals
    trip = scope.require_trip(session, user, trip_id, edit=True)
    q = session.query(TripActivity).filter(TripActivity.trip_id == trip.id,
                                           TripActivity.proposed_start.isnot(None),
                                           TripActivity.type != proposals.NOTE)
    if body is not None and body.ids is not None:
        q = q.filter(TripActivity.id.in_(body.ids or [""]))
    locked = []
    for a in q.order_by(TripActivity.id).all():
        proposals.lock(a)
        locked.append(a.id)
    session.commit()
    return LockAllOut(locked=len(locked), ids=locked)


# SPEC-5 §6.8: before the questionnaire this is a 409 with `code` and `url`
# beside the string `detail`; listed so the apps' schemas carry it.
_PROFILE_REQUIRED_409 = {409: {"description": "No packing profile yet: send the person to `url`.",
                               "content": {"application/json": {"schema": {
                                   "type": "object",
                                   "properties": {"detail": {"type": "string"},
                                                  "code": {"type": "string",
                                                           "enum": ["packing_profile_required"]},
                                                  "url": {"type": "string"}},
                                   "required": ["detail", "code", "url"]}}}}}


@router.post("/trips/{trip_id}/packing/generate", response_model=PackingOut,
             responses=_PROFILE_REQUIRED_409)
def api_generate_packing(trip_id: str, user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """Generate/regenerate the CALLER's own packing plan (per-user, D-123)."""
    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    from app.resolving import load_homes_for_user
    from app.trips.routes import _airport_resolver, _photon
    from planning.runner import generate_plan
    generate_plan(session, trip, resolve_airport=_airport_resolver(), geocoder=_photon(),
                  home_profiles=load_homes_for_user(session, user.id),
                  user_id=user.id, traveler_id=user.traveler_id)
    return _packing_out(session, trip.id, user) or PackingOut(items=[])


# YONDER-411 part 2: which of your bags and templates a trip's list uses, as
# the web's packing section sets them. Your own list only (D-123) and your own
# bags and templates (SPEC-5 §6.6); edit access to the trip, as on the web.
class TripBagsIn(BaseModel):
    bag_ids: list[str] = Field(max_length=20, description="Your bags (GET /me/bags), in "
                                                          "order; [] packs with none.")


class TripTemplatesIn(BaseModel):
    template_ids: list[str] = Field(max_length=50, description="Your templates; [] goes back "
                                                               "to what the trip suggests.")


@router.put("/trips/{trip_id}/packing/bags", response_model=PackingOut,
            responses=_PROFILE_REQUIRED_409)
def api_set_trip_bags(trip_id: str, body: TripBagsIn, user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """Pick the bags for your list on this trip (D-232) and put its lines in
    them, without re-generating (SPEC-5 §6.10.1). With no list yet, one is
    generated with them. A bag that isn't yours: 422."""
    from app.trips.routes import set_trip_bags
    from planning.runner import bag_infos
    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    mine = {b.id for b in bag_infos(session, user.id)}
    bad = [b for b in body.bag_ids if b not in mine]
    if bad:
        raise HTTPException(status_code=422, detail=f"bag_ids: not your bags: {', '.join(bad)}")
    set_trip_bags(session, trip, user.id, user.traveler_id, body.bag_ids)
    return _packing_out(session, trip.id, user) or PackingOut(items=[])


@router.put("/trips/{trip_id}/packing/templates", response_model=PackingOut,
            responses=_PROFILE_REQUIRED_409)
def api_set_trip_templates(trip_id: str, body: TripTemplatesIn,
                           user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """Set which of your templates your list on this trip uses, and re-generate
    it with them (SPEC-5 §6.7.3). An empty list goes back to what the trip
    suggests. A template that isn't yours: 422."""
    from app.models import PackingTemplate
    from app.trips.routes import regenerate_with_templates
    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    mine = {t for (t,) in session.query(PackingTemplate.id)
            .filter(PackingTemplate.user_id == user.id)}
    bad = [t for t in body.template_ids if t not in mine]
    if bad:
        raise HTTPException(status_code=422,
                            detail=f"template_ids: not your templates: {', '.join(bad)}")
    regenerate_with_templates(session, trip, user.id, user.traveler_id,
                              list(dict.fromkeys(body.template_ids)))
    return _packing_out(session, trip.id, user) or PackingOut(items=[])


@router.patch("/trips/{trip_id}/packing-items/{item_id}", response_model=PackingItemOut)
def api_update_packing_item(trip_id: str, item_id: str, body: PackingItemPatch,
                            user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Check off / edit ONE of the caller's own packing lines (the phone use case)."""
    scope.require_trip(session, user, trip_id, edit=True, own=True)
    i = session.get(PackingItem, item_id)
    if i is None or i.trip_id != trip_id or i.user_id != user.id:
        raise HTTPException(404, "packing item not found")
    if body.status is not None:
        if body.status not in ("draft", "packed", "removed"):
            raise HTTPException(400, "status must be draft | packed | removed")
        i.status = body.status
    if body.quantity is not None:
        i.quantity = max(1, min(99, body.quantity))
        i.edited = True
    if body.bag is not None:
        i.bag = body.bag
        i.edited = True
    if body.label is not None and body.label.strip():
        i.label = body.label.strip()[:128]
        i.edited = True
    session.commit()
    session.refresh(i)
    return _packing_item_out(i)


@router.post("/trips/{trip_id}/packing-items", response_model=PackingItemOut, status_code=201)
def api_add_packing_item(trip_id: str, body: PackingItemIn,
                         user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Add a custom line to the caller's own packing list."""
    import uuid as _uuid
    scope.require_trip(session, user, trip_id, edit=True, own=True)
    label = (body.label or "").strip()[:128]
    if not label:
        raise HTTPException(400, "label required")
    i = PackingItem(trip_id=trip_id, user_id=user.id,
                    item_key=f"custom:{_uuid.uuid4().hex}", label=label,
                    category=body.category or "activity",
                    quantity=max(1, min(99, body.quantity)), bag=body.bag,
                    source="custom", status="draft", edited=True)
    session.add(i)
    session.commit()
    session.refresh(i)
    return _packing_item_out(i)


@router.get("/activity-types", response_model=list[ActivityTypeOut])
def api_activity_types(user=Depends(authn.current_user)):
    """The timeline activity types and the `values` fields each one takes."""
    from app.trips import types as at
    return [ActivityTypeOut(key=t.key, label=t.label,
                            fields=[dict(f) for f in t.fields])
            for t in at.TRIP_ACTIVITY_TYPES.values()]


# --------------------------------------------------------------------------- Discover: saved research (YONDER-108)
RESEARCH_TOPIC = "research"
PHRASES_TOPIC = "language_local"
MAX_ITEMS = 200


def _finding_out(f: DiscoveryFinding) -> FindingOut:
    from discover import attribution, policy
    from app.trips.routes import finding_edit_kind
    return FindingOut(id=f.id, topic=f.topic, place_key=f.place_key, body_md=f.body_md,
                      data=f.data, confidence=f.confidence, status=f.status,
                      sources=f.sources, locked=policy.is_locked(f),
                      external=policy.is_external(f), agent=policy.agent_label(f),
                      edit_kind=finding_edit_kind(f), lockable=policy.is_lockable(f.topic),
                      attribution=attribution.for_finding(f.resolver))


def save_research_finding(session: Session, user, trip_id: str, body: FindingIn,
                          agent: str | None = None) -> FindingOut:
    """Save an external AI agent's finding onto the CALLER's Discover tab for a
    trip they can edit, keyed (trip, user, topic, place_key) — the same key the
    local Discover run uses, so an agent can update e.g. the Food finding for
    "CA:Banff". Rules (discover/policy.py): only EXTERNAL_TOPICS; a LOCKED
    finding (plugs/visa/language, approved or edited) is refused with 409 — the
    lock is absolute; anything else is superseded, the old version kept in
    `data["history"]`. The result is a draft marked `resolver="agent"` with
    `data["agent"]` = `agent` (the connecting credential's name, supplied by
    the caller — never by the agent's own input), which a local whole-trip run
    then never overwrites. Never touches anyone else's Discover.

    4.5: food/events may carry `items` (synced as that finding's rows: they
    replace the list, keeping rows the person hid, edited or put on the
    timeline; `replace_items=False` only adds/updates), with `body_md` as the
    city summary. language_local carries structured `phrases`."""
    from datetime import timezone

    from discover import items as discovery_items
    from discover import policy
    from discover.resolvers.language_local import render_phrases

    trip = scope.require_trip(session, user, trip_id, edit=True, own=True)
    topic = (body.topic or RESEARCH_TOPIC).strip()
    if topic not in policy.EXTERNAL_TOPICS:
        raise HTTPException(400, f"topic must be one of {', '.join(policy.EXTERNAL_TOPICS)}")
    if body.items is not None and topic not in discovery_items.ITEM_TOPICS:
        raise HTTPException(400, "items are only for the food and events topics")
    if (body.phrases is not None) != (topic == PHRASES_TOPIC):
        raise HTTPException(400, "phrases go with topic language_local, and that topic "
                                 "needs phrases")
    rows = []
    try:
        rows = [discovery_items.row_from_input(topic, i.model_dump())
                for i in (body.items or [])[:MAX_ITEMS]]
    except ValueError as e:
        raise HTTPException(400, str(e))
    title = (body.title or "").strip()[:200]
    text = (body.body_md or "").strip()
    if topic == PHRASES_TOPIC:
        ph = body.phrases.model_dump()
        if not (ph["register_summary"].strip() or ph["greetings"] or ph["expressions"]):
            raise HTTPException(400, "phrases need a register_summary, greetings or expressions")
    st = None
    if body.safety_transport is not None:
        if topic != "safety":
            raise HTTPException(400, "safety_transport goes with topic safety")
        st = _safety_data(body.safety_transport)
        if st is None:
            raise HTTPException(400, "safety_transport needs a safety summary, advisories "
                                     "or scams, or a transport summary")
    if not title or not (text or rows or st or topic == PHRASES_TOPIC):
        raise HTTPException(400, "title and body_md are required")
    place_key = (body.place_key or "").strip()[:128]
    if not place_key:
        if topic != RESEARCH_TOPIC:
            raise HTTPException(400, "place_key is required for this topic (a country code "
                                     "like \"CA\" or a city key like \"CA:Banff\")")
        place_key = "trip"
    if topic == PHRASES_TOPIC:
        md = render_phrases(title, ph["register_summary"].strip(), ph["greetings"],
                            ph["expressions"], [e for e in ph["etiquette"] if e.strip()])
    elif st is not None:
        from discover.grounding import corroborate
        from discover.resolvers.safety import render_safety
        sd = st["safety"] or {}
        md = render_safety(title, sd, sd.get("advisories") or [], sd.get("scams") or [],
                           corroborate([a["source_url"] for a in sd.get("advisories") or []]),
                           st["transport"])
        if text:
            md += "\n\n" + text
    else:
        md = f"**{title}**\n\n{text}"[:100_000]
    sources = [{"title": (s.title or s.url)[:300], "url": s.url[:2000]}
               for s in body.sources[:50] if s.url.startswith(("http://", "https://"))]
    if st is not None:          # every advisory's source is a source of the finding
        seen = {s["url"] for s in sources}
        for a in (st["safety"] or {}).get("advisories") or []:
            if a["source_url"] not in seen:
                seen.add(a["source_url"])
                sources.append({"title": a["source_url"], "url": a["source_url"]})
    f = (session.query(DiscoveryFinding)
         .filter(DiscoveryFinding.trip_id == trip.id, DiscoveryFinding.user_id == user.id,
                 DiscoveryFinding.topic == topic,
                 DiscoveryFinding.place_key == place_key).first())
    history: list = []
    if f is None:
        f = DiscoveryFinding(trip_id=trip.id, user_id=user.id, topic=topic,
                             place_key=place_key)
        session.add(f)
    else:
        if policy.is_locked(f):
            raise HTTPException(409, f"the {topic} finding for {place_key!r} is locked "
                                     "on the Discover tab; the person must unlock it first")
        history = policy.history_with(f, md)
    f.scope = "trip" if place_key == "trip" else ("country" if ":" not in place_key else "city")
    f.status = "draft"
    f.body_md = md
    f.sources = sources
    f.resolver = policy.EXTERNAL_RESOLVER
    f.confidence = None
    agent_name = (agent or policy.DEFAULT_AGENT)[:128]
    f.data = {"title": title, "agent": agent_name, "history": history}
    if topic in discovery_items.ITEM_TOPICS and text:
        f.data["summary"] = text                      # the city write-up (4.5)
    if st is not None:
        f.data.update(st)                              # renders as subsections (4.5)
    if topic == PHRASES_TOPIC:
        f.data.update({"register_summary": ph["register_summary"].strip(),
                       "greetings": ph["greetings"], "expressions": ph["expressions"],
                       "etiquette": [e for e in ph["etiquette"] if e.strip()]})
    f.generated_at = datetime.now(timezone.utc)
    if body.items is not None:
        session.flush()
        discovery_items.sync_items(session, f, rows, origin="agent", agent=agent_name,
                                   prune=body.replace_items)
    session.commit()
    session.refresh(f)
    return _finding_out(f)


def _safety_data(body: SafetyTransportIn) -> dict | None:
    """Clean an agent's Safety & Transport into the resolver's stored shape.
    Advisories need an http(s) source; empty parts are dropped."""
    from discover.grounding import corroborate

    def strs(xs, n=20):
        return [x.strip()[:500] for x in (xs or [])[:n] if x and x.strip()]

    safety = transport = None
    if body.safety:
        adv = [{"text": a.text.strip()[:1000], "source_url": a.source_url.strip()[:2000]}
               for a in body.safety.advisories[:20]
               if a.text.strip() and a.source_url.strip().startswith(("http://", "https://"))]
        summary = body.safety.summary.strip()[:3000]
        scams = strs(body.safety.scams)
        if summary or adv or scams:
            safety = {"summary": summary, "advisories": adv, "scams": scams,
                      "corroborated": corroborate([a["source_url"] for a in adv]).corroborated}
    if body.transport and body.transport.summary.strip():
        t = body.transport
        transport = {"summary": t.summary.strip()[:3000],
                     "public_transit": t.public_transit.strip()[:2000],
                     "from_airport": t.from_airport.strip()[:2000],
                     "ride_hailing": strs(t.ride_hailing), "apps": strs(t.apps),
                     "tips": strs(t.tips)}
    if not (safety or transport):
        return None
    return {"safety": safety, "transport": transport}


def my_discovery_profile(session: Session, user) -> dict:
    """The caller's own discovery profile (dietary, cuisines to avoid, budget,
    drink/activity interests, mobility), labelled, with how to apply it."""
    from app.trips.routes import discovery_profile_public
    trav = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    return discovery_profile_public(session, trav, user_id=user.id)


# --------------------------------------------------------------------------- your preferences (5.1)
# YONDER-408: some people never sign in to the web, so the apps view and change
# their own discovery and packing profiles, or with `?for=` those of a person
# without a login whom they may act for: the web's rule (`scope.can_act_for`,
# SPEC-16 §4), so never someone with an account (D-211). The MCP tools are always
# the caller's own. The web and these routes build what's stored with the same functions
# (`discovery_values`, `questionnaire_answers`), so they save the same way; the
# API is stricter only in refusing (422) a choice it doesn't know, which an app
# built from the `options` never sends.
NO_TRAVELLER_MESSAGE = ("Your account isn't linked to a traveller yet, so there's "
                        "nowhere to keep your preferences. An admin can link it.")
_Str = Annotated[str, Field(max_length=200)]


class DiscoveryFoodIn(BaseModel):
    dietary_restrictions: list[_Str] | None = Field(None, max_length=50,
        description="Keys from options.dietary, or your own words (D-93).")
    cuisine_likes: list[str] | None = Field(None, max_length=200,
        description="Cuisine keys from options.cuisine_groups.")
    cuisine_dislikes: list[str] | None = Field(None, max_length=200,
        description="Cuisine keys from options.cuisine_groups; never also a like.")
    allergies: str | None = Field(None, max_length=1000)
    budget_ceiling: int | None = Field(None, ge=0, le=4, description="0 = no limit, 1–4 = $–$$$$.")
    prefer_local: bool | None = None


class DiscoveryInterestsIn(BaseModel):
    interests: list[str] | None = Field(None, max_length=50)


class DiscoveryPracticalIn(BaseModel):
    mobility: str | None = Field(None, description="A key from options.mobility.")


class DiscoveryProfileIn(BaseModel):
    """Your discovery profile, as the keys GET …/discovery-profile/editor returns."""
    food: DiscoveryFoodIn | None = None
    drink: DiscoveryInterestsIn | None = None
    activity: DiscoveryInterestsIn | None = None
    practical: DiscoveryPracticalIn | None = None
    notes: str | None = Field(None, max_length=2000)


def _own_traveller(session: Session, user) -> TravelerIdentity:
    """The signed-in person's own traveller, or 409: a profile lives on it."""
    trav = session.get(TravelerIdentity, user.traveler_id) if user.traveler_id else None
    if trav is None:
        raise HTTPException(status_code=409, detail=NO_TRAVELLER_MESSAGE)
    return trav


ForPerson = Annotated[int | None, Query(alias="for", ge=1, le=2**31 - 1, description=(
    "The traveller id of a person without a login whom you look after (SPEC-16). "
    "Leave out for your own."))]


def _profile_of(session: Session, user, for_id: int | None, *,
                write: bool = False) -> TravelerIdentity:
    """Whose profile a request is about. 404 for someone the caller can't act for,
    never their own instead; before a write, the answer is held (`acting.hold`)."""
    from app import acting
    if for_id is None or for_id == user.traveler_id:
        own = _own_traveller(session, user)
        return acting.hold_own(session, user) if write else own
    if write:
        trav = acting.hold(session, user, for_id)
    else:
        trav = (session.get(TravelerIdentity, for_id)
                if scope.can_act_for(session, user, for_id) else None)
    if trav is None:
        raise HTTPException(status_code=404, detail="not found")
    return trav


def _account_for(user, traveler: TravelerIdentity) -> str | None:
    """Whose words a profile is, read or saved by this caller: their own, or
    nobody's when they look after the person (D-294)."""
    return user.id if traveler.id == user.traveler_id else None


@router.get("/me/discovery-profile")
def api_my_discovery_profile(for_id: ForPerson = None, user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Your discovery profile — what Discover (and your agents) research with."""
    if for_id is None or for_id == user.traveler_id:
        return my_discovery_profile(session, user)
    from app.trips.routes import discovery_profile_public
    # No user_id: what's hidden as "not my thing" is an account's, not theirs.
    return discovery_profile_public(session, _profile_of(session, user, for_id))


def _unknown(field: str, given, known) -> None:
    bad = [x for x in given or () if x not in known]
    if bad:
        raise HTTPException(status_code=422,
                            detail=f"{field}: not a known choice: {', '.join(map(str, bad))}")


def _discovery_save(session: Session, user, body: DiscoveryProfileIn, for_id: int | None, *,
                    merge: bool) -> dict:
    from discover import cuisines
    from app.trips.routes import (DISCOVERY_DRINKS, DISCOVERY_MOBILITY, _ACTIVITY_KEYS,
                                  discovery_editor, discovery_values, save_discovery_values)
    trav = _profile_of(session, user, for_id, write=True)
    # PATCH starts from what's stored, so an app that doesn't know a newer field
    # never clears it; PUT starts from a blank profile.
    base = discovery_editor(session, trav, _account_for(user, trav))["values"] if merge else {
        "food": {}, "drink": {}, "activity": {}, "practical": {}, "notes": ""}
    sent = body.model_dump(exclude_unset=True)
    for section in ("food", "drink", "activity", "practical"):
        base[section] = {**base[section], **(sent.get(section) or {})}
    if "notes" in sent:
        base["notes"] = sent["notes"]
    food, practical = base["food"], base["practical"]
    _unknown("food.cuisine_likes", food.get("cuisine_likes"), cuisines.labels())
    _unknown("food.cuisine_dislikes", food.get("cuisine_dislikes"), cuisines.labels())
    both = set(food.get("cuisine_likes") or ()) & set(food.get("cuisine_dislikes") or ())
    if both:
        raise HTTPException(status_code=422, detail="A cuisine can't be both liked and "
                            f"disliked: {', '.join(sorted(both))}")
    _unknown("drink.interests", base["drink"].get("interests"), {k for k, _ in DISCOVERY_DRINKS})
    _unknown("activity.interests", base["activity"].get("interests"), _ACTIVITY_KEYS)
    if practical.get("mobility") is not None:
        _unknown("practical.mobility", [practical["mobility"]], {k for k, _ in DISCOVERY_MOBILITY})
    values = discovery_values(
        dietary=food.get("dietary_restrictions") or (), allergies=food.get("allergies") or "",
        prefer_local=bool(food.get("prefer_local")), budget=food.get("budget_ceiling") or 0,
        likes=food.get("cuisine_likes") or (), dislikes=food.get("cuisine_dislikes") or (),
        drinks=base["drink"].get("interests") or (),
        activities=base["activity"].get("interests") or (),
        mobility=practical.get("mobility") or "no_limits", notes=base.get("notes") or "")
    save_discovery_values(session, trav, values, account=_account_for(user, trav))
    session.commit()
    return discovery_editor(session, trav, _account_for(user, trav))


@router.get("/me/discovery-profile/editor")
def api_my_discovery_editor(for_id: ForPerson = None, user=Depends(authn.current_user),
                            session: Session = Depends(get_session)):
    """Your discovery profile to edit (YONDER-408): the stored keys, which you
    can send back unchanged, and every choice the form offers (`options`).
    `exists` is false until it's first saved; a new profile starts with every
    activity ticked, as on the web. `notice` says why it is empty when another
    account kept the saved one: saving replaces that. Read GET /me/discovery-profile for the
    labelled form agents use."""
    from app.trips.routes import discovery_editor
    trav = _profile_of(session, user, for_id)
    return discovery_editor(session, trav, _account_for(user, trav))


@router.patch("/me/discovery-profile")
def api_patch_my_discovery_profile(body: DiscoveryProfileIn, for_id: ForPerson = None,
                                   user=Depends(authn.current_user),
                                   session: Session = Depends(get_session)):
    """Change part of your discovery profile (YONDER-408). Only the fields you
    send change; everything else keeps its saved value. This is the write the
    apps should use. Returns the profile as …/editor does."""
    return _discovery_save(session, user, body, for_id, merge=True)


@router.put("/me/discovery-profile")
def api_put_my_discovery_profile(body: DiscoveryProfileIn, for_id: ForPerson = None,
                                 user=Depends(authn.current_user),
                                 session: Session = Depends(get_session)):
    """Replace your whole discovery profile (YONDER-408). A field you leave out
    is cleared to its blank value, so send every field (prefer PATCH)."""
    return _discovery_save(session, user, body, for_id, merge=False)


class PackingQuestionnaireIn(BaseModel):
    """The questionnaire's answers, as keys from options.questions."""
    style: str
    footwear: str
    clothing: list[str] = Field(default_factory=list, max_length=50)
    care: list[str] = Field(default_factory=list, max_length=50)
    tech: list[str] = Field(default_factory=list, max_length=50)
    gear: list[str] = Field(default_factory=list, max_length=50,
                            description="Organisers you own; bags go in `bags`.")
    bags: dict[str, Annotated[int, Field(ge=0, le=99)]] = Field(
        default_factory=dict, description="How many of each bag you own.")


class PackingPreferencesIn(BaseModel):
    # A questionnaire sent here is refused, not ignored: it goes with PUT.
    model_config = ConfigDict(extra="forbid")
    laundry_comfort: str | None = None
    packing_style: str | None = None
    climate_preference: str | None = None


class PackingProfileIn(PackingPreferencesIn):
    questionnaire: PackingQuestionnaireIn


def _check_preferences(sent: dict) -> None:
    from app.trips.packing_settings import PREFERENCES
    for key, _label, _default, opts in PREFERENCES:
        if sent.get(key) is not None:
            _unknown(key, [sent[key]], {o for o, _ in opts})


@router.get("/me/packing-profile")
def api_my_packing_profile(for_id: ForPerson = None, user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """Your packing profile (YONDER-408): the questionnaire's answers and the
    packing preferences as keys, every choice the form offers (`options`), and
    how many inventory items, templates and bags you have. `answered` is false
    until the questionnaire is first saved. `notice` says why it is empty when
    another account kept the saved one: saving replaces that."""
    from app.trips.packing_settings import packing_editor
    trav = _profile_of(session, user, for_id)
    return packing_editor(session, trav.id, user, own=trav.id == user.traveler_id)


@router.put("/me/packing-profile")
def api_put_my_packing_profile(body: PackingProfileIn, for_id: ForPerson = None,
                               user=Depends(authn.current_user),
                               session: Session = Depends(get_session)):
    """Save the questionnaire, as the web's Save does (YONDER-408, SPEC-5 §6.3):
    it replaces your answers, and adds to your inventory and bags from them
    (add-only, so saving again is safe). A preference you leave out keeps its
    saved value. Returns the profile plus `inventory_added` and `bags_added`.
    With `for`, nothing is added: the inventory is an account's (§6.6)."""
    from app.trips import packing_settings as ps
    from planning import catalog
    trav = _profile_of(session, user, for_id, write=True)
    own = trav.id == user.traveler_id
    q, choices = body.questionnaire, catalog.QUESTIONNAIRE
    for key in ("clothing", "care", "tech", "gear"):
        _unknown(f"questionnaire.{key}", getattr(q, key), choices[key])
    _unknown("questionnaire.bags", q.bags, catalog.BAG_ANSWERS)
    sent = body.model_dump(exclude={"questionnaire"}, exclude_unset=True)
    _check_preferences(sent)
    answers = ps.questionnaire_answers(style=q.style, footwear=q.footwear, clothing=q.clothing,
                                       care=q.care, tech=q.tech, gear=q.gear, bags=q.bags)
    if answers is None:
        raise HTTPException(status_code=422,
                            detail="Pick a clothing style and a footwear answer.")
    stored = ps.packing_editor(session, trav.id, user, own=own)["preferences"]
    prefs = ps.preference_values({**stored, **{k: v for k, v in sent.items() if v is not None}})
    added, bags_added = ps.save_questionnaire(session, trav.id, answers, prefs,
                                              account=_account_for(user, trav),
                                              seed=own, user_id=user.id)
    session.commit()
    return {**ps.packing_editor(session, trav.id, user, own=own),
            "inventory_added": added, "bags_added": bags_added}


@router.patch("/me/packing-profile")
def api_patch_my_packing_profile(body: PackingPreferencesIn, for_id: ForPerson = None,
                                 user=Depends(authn.current_user),
                                 session: Session = Depends(get_session)):
    """Change your packing preferences only (YONDER-408). The questionnaire and
    your inventory are left as they are; send the questionnaire with PUT."""
    from app.trips import packing_settings as ps
    trav = _profile_of(session, user, for_id, write=True)
    sent = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    _check_preferences(sent)
    ps.save_preferences(session, trav.id, sent, account=_account_for(user, trav))
    session.commit()
    return ps.packing_editor(session, trav.id, user, own=trav.id == user.traveler_id)


# --------------------------------------------- people without a login in your household (5.3)
# SPEC-16 §9. The rules and refusals are app/households.py's, as on the web. A
# child getting a login is answered on the web (the manager reads who asks first).
class HouseholdPersonOut(BaseModel):
    id: int = Field(description="A traveller id: the `for` of the profile endpoints.")
    name: str


class HouseholdPeopleOut(BaseModel):
    can_manage: bool = Field(description="You are a manager: you can add, change and "
                                         "remove them, and open their profiles with `for`.")
    people: list[HouseholdPersonOut]
    can_bring: list[HouseholdPersonOut] = Field(
        description="Travellers without a login that you made, whom you can bring in. "
                    "Empty unless you are a manager.")


class HouseholdPersonIn(BaseModel):
    """Either a new person by `name`, or one of `can_bring` by `traveler_id`."""
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, max_length=200)
    traveler_id: int | None = Field(None, ge=1, le=2**31 - 1)


class HouseholdPersonPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=200)


PersonId = Annotated[int, PathParam(ge=1, le=2**31 - 1)]


def _household_do(what, *args):
    from app import households
    try:
        return what(*args)
    except households.NotFound:
        raise HTTPException(status_code=404, detail="not found") from None
    except households.NotManager:
        raise HTTPException(status_code=403,
                            detail="only a manager of the household can do this") from None
    except households.Refused as why:
        raise HTTPException(status_code=409, detail=str(why)) from None


def _household_people(session: Session, user) -> HouseholdPeopleOut:
    from app import households
    me = scope.household_of(session, user)
    if me is None:
        raise HTTPException(status_code=404, detail="not found")
    manager = scope.is_household_manager(session, user)

    def out(rows):
        return [HouseholdPersonOut(id=t.id, name=t.display_name) for t in rows]
    return HouseholdPeopleOut(
        can_manage=manager, people=out(households.people(session, me.household_id)),
        can_bring=out(households.can_bring(session, user)) if manager else [])


@router.get("/me/household/people", response_model=HouseholdPeopleOut)
def api_household_people(user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """The people without a login in your household, by name (SPEC-16). 404 when
    you aren't in one."""
    return _household_people(session, user)


@router.post("/me/household/people", response_model=HouseholdPeopleOut)
def api_add_household_person(body: HouseholdPersonIn, user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Add someone without a login (managers only): a new person by name, or a
    traveller you made."""
    from app import households
    if (body.name is None) == (body.traveler_id is None):
        raise HTTPException(status_code=422, detail="Send either name or traveler_id.")
    if body.traveler_id is None:
        _household_do(households.add_person, session, user, body.name)
    else:
        _household_do(households.bring_in, session, user, body.traveler_id)
    return _household_people(session, user)


@router.patch("/me/household/people/{person_id}", response_model=HouseholdPeopleOut)
def api_rename_household_person(person_id: PersonId, body: HouseholdPersonPatch,
                                user=Depends(authn.current_user),
                                session: Session = Depends(get_session)):
    from app import households
    _household_do(households.rename_person, session, user, person_id, body.name)
    return _household_people(session, user)


@router.delete("/me/household/people/{person_id}", response_model=HouseholdPeopleOut)
def api_remove_household_person(person_id: PersonId, user=Depends(authn.current_user),
                                session: Session = Depends(get_session)):
    """Delete them, with their homes, travel details, packing and preferences. A
    trip they are on keeps their name. It can't be undone."""
    from app import households
    _household_do(households.remove_person, session, user, person_id)
    return _household_people(session, user)


@router.post("/me/household/people/{person_id}/hand-back", response_model=HouseholdPeopleOut)
def api_hand_back_household_person(person_id: PersonId, user=Depends(authn.current_user),
                                   session: Session = Depends(get_session)):
    """Take them out of the household with everything entered for them. They go
    back to the manager who added them."""
    from app import households
    _household_do(households.hand_back, session, user, person_id)
    return _household_people(session, user)


# --------------------------------------------- managed accounts in your household (5.3)
# SPEC-16 §4.1, §9. Only what can be undone and lets nobody in: creating an account, a
# sign-in link, clearing a second step, deleting and releasing take a fresh confirmation
# (SPEC-13 §3.2), so they are on the web. First-party apps only: an assistant or a
# script has no say in who can sign in.
class ManagedAccountOut(BaseModel):
    id: str
    username: str
    name: str | None = Field(None, description="Their traveller's name.")
    sign_in: str = Field(description="local, oidc or proxy.")
    active: bool = Field(description="False: turned off. Nobody can sign in to it.")
    can_turn_on: bool = Field(description="A manager turned it off, so you can turn it on. "
                                          "False for one an admin turned off.")
    waits: bool = Field(description="Nobody can sign in to it until a manager has said it is "
                                    "right, on the web under Account.")
    deletion_due_at: Instant = None


class ManagedAccountsOut(BaseModel):
    accounts: list[ManagedAccountOut]
    can_create: bool = Field(description="You can create one at `<server>/settings/household`.")
    why_not: str = Field("", description="Why you can't, to show as it is.")


def _managed_out(request: Request, session: Session, user) -> ManagedAccountsOut:
    from app import managed_accounts
    if scope.household_of(session, user) is None:
        raise HTTPException(status_code=404, detail="not found")
    if not scope.is_household_manager(session, user):
        _household_do(_not_manager)
    why = managed_accounts.cannot_create(session, user, request)
    return ManagedAccountsOut(can_create=not why, why_not=why, accounts=[
        ManagedAccountOut(id=a["id"], username=a["username"], name=a["name"],
                          sign_in=a["sign_in"], active=a["active"],
                          can_turn_on=a["turned_off"] and not a["active"], waits=a["waits"],
                          deletion_due_at=a["deletion_due_at"])
        for a in managed_accounts.listed(session, user)])


def _not_manager():
    from app import households
    raise households.NotManager


@router.get("/me/household/accounts", response_model=ManagedAccountsOut)
def api_managed_accounts(request: Request, user=Depends(authn.first_party_user),
                         session: Session = Depends(get_session)):
    """The accounts your household manages (managers only). Their trips are in
    `GET /trips?managed=true`."""
    return _managed_out(request, session, user)


@router.post("/me/household/accounts/{account_id}/off", response_model=ManagedAccountsOut)
def api_managed_account_off(account_id: str, request: Request,
                            user=Depends(authn.first_party_user),
                            session: Session = Depends(get_session)):
    """Turn it off: it is signed out everywhere, and nobody can sign in to it."""
    from app import managed_accounts
    _household_do(managed_accounts.turn_off, session, user, account_id)
    return _managed_out(request, session, user)


@router.post("/me/household/accounts/{account_id}/on", response_model=ManagedAccountsOut)
def api_managed_account_on(account_id: str, request: Request,
                           user=Depends(authn.first_party_user),
                           session: Session = Depends(get_session)):
    from app import managed_accounts
    _household_do(managed_accounts.turn_on, session, user, account_id)
    return _managed_out(request, session, user)


@router.post("/me/household/accounts/{account_id}/sign-out", response_model=ManagedAccountsOut)
def api_managed_account_sign_out(account_id: str, request: Request,
                                 user=Depends(authn.first_party_user),
                                 session: Session = Depends(get_session)):
    """End its sessions, apps and tokens. The person signs in again as usual."""
    from app import managed_accounts
    _household_do(managed_accounts.sign_out, session, user, account_id)
    return _managed_out(request, session, user)

# ------------------------------------------------------------------ your household (5.3)
# SPEC-16 §9: the web's Settings › Household for the apps. The rules and refusals are
# app/households.py's. Changes, and the texts managers typed, are for the person's own app
# (`first_party_user`), and there are no MCP tools: an assistant neither joins, invites
# nor decides what is shared. Saying who a doubted member or manager is takes a second
# step, and is on the web only (SPEC-17 §3.2).
class HouseholdMemberOut(BaseModel):
    user_id: str
    username: str
    name: str | None = None
    manager: bool
    waiting: bool = Field(description="A manager who can do nothing yet, or a member who is "
                                      "shared no trips yet, until a manager confirms them on "
                                      "the web.")
    you: bool


class HouseholdOut(BaseModel):
    name: str
    can_manage: bool
    members: list[HouseholdMemberOut]
    share_new_trips: bool = Field(description="Your own choice: the trips you make are shared "
                                              "with the household, to view, with their notes "
                                              "and booking references: say so before they "
                                              "choose. Off by default. Nobody else is told, "
                                              "but whoever sees such a trip can tell.")
    shared_trips: int = Field(description="How many of your trips the household sees that way.")


class HouseholdNameIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=200)


class HouseholdSharingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    share_new_trips: bool
    end_shared: bool = Field(False, description="With false: also take back the trips shared "
                                                "this way so far.")


class HouseholdGoIn(BaseModel):
    """Leaving or closing. `copies`: people without a login to take a copy of."""
    model_config = ConfigDict(extra="forbid")
    copies: list[PersonId] = Field([], max_length=100)


class HouseholdInviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    who: str = Field(max_length=300, description="An exact username or email.")


class HouseholdInviteOut(BaseModel):
    id: str
    who: str | None = Field(None, description="What was typed; null for a one-time link. It "
                                              "waits until it ends, whether or not it matches "
                                              "an account, and also after a no.")
    created_at: datetime
    expires_at: datetime


class HouseholdLinkOut(BaseModel):
    url: str = Field(description="Shown once: it can't be read again.")


class HouseholdIncomingOut(BaseModel):
    id: str
    household: str
    from_username: str
    expires_at: datetime


class HouseholdCodeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(max_length=200)


def _household_out(session: Session, user) -> HouseholdOut:
    from app import household_sharing, households
    from app.models import Household
    me = scope.household_of(session, user)
    if me is None:
        raise HTTPException(status_code=404, detail="not found")
    return HouseholdOut(
        name=session.get(Household, me.household_id).name,
        can_manage=scope.is_household_manager(session, user),
        members=[HouseholdMemberOut(user_id=p["user_id"], username=p["username"], name=p["name"],
                                    manager=p["manager"], waiting=p["waits"] or p["unsure"],
                                    you=p["user_id"] == user.id)
                 for p in households.members(session, me.household_id)],
        share_new_trips=me.shares_since is not None,
        shared_trips=household_sharing.shared_count(session, user))


@router.get("/me/household", response_model=HouseholdOut)
def api_household(user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Your household and who is in it (SPEC-16). 404 when you aren't in one."""
    return _household_out(session, user)


@router.post("/me/household", response_model=HouseholdOut, status_code=201)
def api_create_household(body: HouseholdNameIn, user=Depends(authn.first_party_user),
                         session: Session = Depends(get_session)):
    """Start one, as its manager. 409 when you are in one already."""
    from app import households
    _household_do(households.create, session, user, body.name)
    return _household_out(session, user)


@router.patch("/me/household", response_model=HouseholdOut)
def api_rename_household(body: HouseholdNameIn, user=Depends(authn.first_party_user),
                         session: Session = Depends(get_session)):
    """Managers only."""
    from app import households
    _household_do(households.rename, session, user, body.name)
    return _household_out(session, user)


@router.put("/me/household/sharing", response_model=HouseholdOut)
def api_household_sharing(body: HouseholdSharingIn, user=Depends(authn.first_party_user),
                          session: Session = Depends(get_session)):
    """Share the trips you make from now on with your household, to view (D-300), or stop.
    Never trips you have already, and nobody can choose it for you. DELETE
    /trips/{id}/household-shares takes one trip back."""
    from app import household_sharing
    if body.share_new_trips and body.end_shared:
        raise HTTPException(status_code=422, detail="end_shared goes with share_new_trips: false")
    _household_do(lambda: household_sharing.turn(session, user, body.share_new_trips,
                                                 end_shared=body.end_shared))
    return _household_out(session, user)


@router.post("/me/household/leave", status_code=204)
def api_leave_household(body: HouseholdGoIn, user=Depends(authn.first_party_user),
                        session: Session = Depends(get_session)):
    """What the household shares ends both ways; trips you are on, and shares made by hand,
    stay. 409 for the only manager: name another, or close it."""
    from app import households
    _household_do(households.leave, session, user, body.copies)
    return Response(status_code=204)


@router.post("/me/household/close", status_code=204)
def api_close_household(body: HouseholdGoIn, user=Depends(authn.first_party_user),
                        session: Session = Depends(get_session)):
    """End the household for everyone (managers only). No trip or account is deleted."""
    from app import households
    _household_do(households.close, session, user, body.copies)
    return Response(status_code=204)


@router.post("/me/household/step-down", response_model=HouseholdOut)
def api_household_step_down(user=Depends(authn.first_party_user),
                            session: Session = Depends(get_session)):
    """Stop being a manager, and stay a member."""
    from app import households
    _household_do(households.step_down, session, user)
    return _household_out(session, user)


@router.post("/me/household/members/{user_id}/manager", response_model=HouseholdOut)
def api_name_household_manager(user_id: str, user=Depends(authn.first_party_user),
                               session: Session = Depends(get_session)):
    """Make a member a manager (managers only). Only they can undo it."""
    from app import households
    _household_do(households.name_manager, session, user, user_id)
    return _household_out(session, user)


@router.delete("/me/household/members/{user_id}", response_model=HouseholdOut)
def api_remove_household_member(user_id: str, user=Depends(authn.first_party_user),
                                session: Session = Depends(get_session)):
    """Take a member out (managers only). 409 for another manager."""
    from app import households
    _household_do(households.remove, session, user, user_id)
    return _household_out(session, user)


def _household_invites(session: Session, user) -> list[HouseholdInviteOut]:
    from app import households
    me = scope.household_of(session, user)
    if me is None:
        raise HTTPException(status_code=404, detail="not found")
    if not scope.is_household_manager(session, user):
        raise HTTPException(status_code=403,
                            detail="only a manager of the household can do this")
    return [HouseholdInviteOut(id=r.id, who=r.typed, created_at=r.created_at,
                               expires_at=r.expires_at)
            for r in households.waiting(session, me.household_id)]


@router.get("/me/household/invites", response_model=list[HouseholdInviteOut])
def api_household_invites(user=Depends(authn.first_party_user),
                          session: Session = Depends(get_session)):
    """Invitations your household sent that still wait (managers only)."""
    return _household_invites(session, user)


@router.post("/me/household/invites", response_model=list[HouseholdInviteOut])
def api_household_invite(body: HouseholdInviteIn, user=Depends(authn.first_party_user),
                         session: Session = Depends(get_session)):
    """Invite an account by its exact username or email (managers only). The answer is
    the same whether or not there is one, and nobody is emailed."""
    from app import households
    _household_do(households.invite, session, user, body.who)
    return _household_invites(session, user)


@router.post("/me/household/links", response_model=HouseholdLinkOut, status_code=201)
def api_household_link(request: Request, response: Response,
                       user=Depends(authn.first_party_user),
                       session: Session = Depends(get_session)):
    """A one-time link for someone with no account yet (managers only)."""
    from app import households
    from app.config import settings
    code = _household_do(households.make_link, session, user)
    response.headers["Cache-Control"] = "no-store"
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return HouseholdLinkOut(url=f"{base}/household/join#{code}")


@router.delete("/me/household/invites/{invite_id}", status_code=204)
def api_cancel_household_invite(invite_id: str, user=Depends(authn.first_party_user),
                                session: Session = Depends(get_session)):
    from app import households
    _household_do(households.cancel_invite, session, user, invite_id)
    return Response(status_code=204)


def _household_incoming(session: Session, user) -> list[HouseholdIncomingOut]:
    from app import households
    return [HouseholdIncomingOut(**r) for r in households.incoming(session, user)]


@router.get("/me/household/incoming", response_model=list[HouseholdIncomingOut])
def api_household_incoming(user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """Households that invite you: who asks and its name, not who is in it. Say before a
    yes that joining shares none of your trips, that you can then choose to share your new
    ones with everyone in it, whoever joins later included, and that its members can add
    you to their trips."""
    return _household_incoming(session, user)


@router.post("/me/household/incoming/claim", response_model=list[HouseholdIncomingOut])
def api_claim_household_link(body: HouseholdCodeIn, user=Depends(authn.first_party_user),
                             session: Session = Depends(get_session)):
    """Bring the code of a one-time link (what follows the `#`). It becomes an invitation to
    you, still to be answered."""
    from app import households
    _household_do(households.claim, session, user, body.code)
    return _household_incoming(session, user)


@router.post("/me/household/incoming/{invite_id}/accept", response_model=HouseholdOut)
def api_accept_household(invite_id: str, after: BackgroundTasks, user=Depends(authn.first_party_user),
                         session: Session = Depends(get_session)):
    """Join. 409 when it has ended, or you are in a household already."""
    from app import households
    if joined := _household_do(households.accept, session, user, invite_id):
        after.add_task(households.tell_joined, user.id, joined)
    return _household_out(session, user)


@router.post("/me/household/incoming/{invite_id}/decline", status_code=204)
def api_decline_household(invite_id: str, user=Depends(authn.first_party_user),
                          session: Session = Depends(get_session)):
    """Say no. The managers aren't told."""
    from app import households
    _household_do(households.decline, session, user, invite_id)
    return Response(status_code=204)


# ----------------------------------------------------------- your inventory, bags, templates (5.1)
# YONDER-408 part 2: what you own, your bags and your packing templates, as the
# web's packing-profile pages edit them. These belong to the account, not the
# traveller (SPEC-5 §6.6), so they need no linked traveller. Every lookup by id
# goes through scope.require_own: someone else's row 404s exactly like a
# missing one.
_Label = Annotated[str, Field(min_length=1, max_length=128)]


class InventoryItemOut(BaseModel):
    id: str
    label: str
    category: str
    type_key: str | None = Field(None, description="The catalogue item it matched, if any.")
    quantity: int
    must_have: bool
    volume_l: float | None = Field(None, description="Your own packed size in litres (D-232).")
    volume_estimate_l: float = Field(description="What the bag fit uses: yours, or the "
                                                 "catalogue's estimate.")


class InventoryItemIn(BaseModel):
    category: str = Field(description="A key from options.categories.")
    label: _Label
    quantity: int = Field(1, ge=1, le=99)


class InventoryItemPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: _Label | None = None
    quantity: int | None = Field(None, ge=1, le=99)
    must_have: bool | None = None
    volume_l: float | None = Field(None, gt=0, le=50,
                                   description="null clears it, so the estimate applies.")


class BagOut(BaseModel):
    id: str
    label: str
    kind: str
    capacity: str | None = None
    capacity_l: float | None = Field(None, description="Litres read from `capacity`, if it "
                                                       "says litres; null when it can't be.")


class BagIn(BaseModel):
    label: Annotated[str, Field(min_length=1, max_length=64)]
    kind: str = Field("backpack", description="A key from options.bag_kinds.")
    capacity: str | None = Field(None, max_length=32, description='Free text, e.g. "40L".')


class BagPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    kind: str | None = None
    capacity: str | None = Field(None, max_length=32, description="null or \"\" clears it.")


class TemplateLineIn(BaseModel):
    inventory_item_id: str
    quantity: int | None = Field(None, ge=1, le=99, description="null: what you own.")


class TemplateIn(BaseModel):
    type_key: str = Field(description="A key from GET …/packing-templates `free_types`.")
    name: Annotated[str, Field(max_length=128)] | None = None
    keyword: Annotated[str, Field(max_length=64)] | None = Field(
        None, description="Required for `custom`; ignored for the other types.")
    items: list[TemplateLineIn] = Field(default_factory=list, max_length=500)


class TemplatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    keyword: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    items: list[TemplateLineIn] | None = Field(None, max_length=500,
                                               description="Replaces every line when sent.")


def _item_out(session: Session, row, items=None, defaults=None) -> InventoryItemOut:
    from planning import bags as bagfit, catalog
    items = items if items is not None else catalog.items(session)
    defaults = defaults if defaults is not None else catalog.volume_defaults()
    return InventoryItemOut(
        id=row.id, label=row.label, category=row.category, type_key=row.type_key,
        quantity=row.quantity, must_have=bool(row.must_have), volume_l=row.volume_l,
        volume_estimate_l=bagfit.volume_for(row.type_key, row.category, items, defaults))


def _bag_out(bag) -> BagOut:
    from planning import bags as bagfit
    return BagOut(id=bag.id, label=bag.label, kind=bag.kind, capacity=bag.capacity,
                  capacity_l=bagfit.capacity_l(bag.capacity))


def _template_out(session: Session, tpl) -> dict:
    from app.models import PackingTemplateItem
    from app.trips.packing_settings import _types
    lines = (session.query(PackingTemplateItem)
             .filter(PackingTemplateItem.template_id == tpl.id).all())
    return {"id": tpl.id, "type_key": tpl.type_key,
            "type": _types().get(tpl.type_key, {}).get("label", tpl.type_key),
            "name": tpl.name, "keyword": tpl.keyword,
            "items": [{"inventory_item_id": l.inventory_item_id, "quantity": l.quantity}
                      for l in lines]}


def _check_lines(session: Session, user, lines) -> list[tuple[str, int | None]]:
    from app.trips.packing_settings import own_inventory_ids
    own = own_inventory_ids(session, user)
    bad = [l.inventory_item_id for l in lines if l.inventory_item_id not in own]
    if bad:
        raise HTTPException(status_code=422,
                            detail=f"items: not in your inventory: {', '.join(bad)}")
    return [(l.inventory_item_id, l.quantity) for l in lines]


@router.get("/me/inventory")
def api_my_inventory(user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """What you own, by category — every category, even an empty one (SPEC-5
    §6.1) — plus your bags and the choices the inventory page offers."""
    from planning import catalog
    from app.models import Bag, InventoryItem
    from app.trips.packing_settings import BAG_KINDS, _own
    from app.trips.routes import PACK_CAT_LABELS, PACK_CAT_ORDER
    rows = _own(session, InventoryItem, user).order_by(InventoryItem.label).all()
    items, defaults = catalog.items(session), catalog.volume_defaults()
    by_cat: dict[str, list] = {}
    for r in rows:
        by_cat.setdefault(r.category, []).append(_item_out(session, r, items, defaults))
    cats = [{"key": c, "label": PACK_CAT_LABELS[c], "items": by_cat.pop(c, [])}
            for c in PACK_CAT_ORDER]
    cats += [{"key": c, "label": c.title(), "items": extra} for c, extra in by_cat.items()]
    bags = _own(session, Bag, user).filter(Bag.enabled.is_(True)).order_by(Bag.label).all()
    return {"categories": cats, "total": len(rows), "bags": [_bag_out(b) for b in bags],
            "options": {
                "categories": [{"key": c, "label": PACK_CAT_LABELS[c]} for c in PACK_CAT_ORDER],
                "bag_kinds": [{"key": k, "label": t} for k, t in BAG_KINDS],
                # Names that match a catalogue item, for the add field's suggestions.
                "catalog_names": sorted({it.get("label", i) for i, it in items.items()}),
            }}


@router.post("/me/inventory", response_model=InventoryItemOut, status_code=201)
def api_add_inventory_item(body: InventoryItemIn, user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """Add something you own. A name that matches a catalogue item becomes that
    type, so packing can match it to a need (SPEC-5 §6.7)."""
    from app.trips.packing_settings import _add_item
    from app.trips.routes import PACK_CAT_LABELS
    label = body.label.strip()[:128]
    if body.category not in PACK_CAT_LABELS:
        raise HTTPException(status_code=422, detail="category: not a known choice")
    if not label:
        raise HTTPException(status_code=422, detail="label: can't be blank")
    row = _add_item(session, user.id, body.category, label, body.quantity)
    session.commit()
    return _item_out(session, row)


@router.patch("/me/inventory/{item_id}", response_model=InventoryItemOut)
def api_patch_inventory_item(item_id: str, body: InventoryItemPatch,
                             user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Rename, re-count, mark must-have or set the packed size of one item. Only
    the fields you send change; `volume_l: null` clears your size."""
    from app import scope
    from app.models import InventoryItem
    row = scope.require_own(session, user, InventoryItem, item_id)
    sent = body.model_dump(exclude_unset=True)
    if (sent.get("label") or "").strip():
        row.label = sent["label"].strip()[:128]
    if sent.get("quantity") is not None:
        row.quantity = sent["quantity"]
    if sent.get("must_have") is not None:
        row.must_have = sent["must_have"]
    if "volume_l" in sent:
        row.volume_l = round(sent["volume_l"], 2) if sent["volume_l"] is not None else None
    session.commit()
    return _item_out(session, row)


@router.delete("/me/inventory/{item_id}", status_code=204)
def api_delete_inventory_item(item_id: str, user=Depends(authn.current_user),
                              session: Session = Depends(get_session)):
    """Delete an item. It leaves your templates; a trip's packed line keeps its
    name (it was packed, whatever happens to the item since)."""
    from app import scope
    from app.models import InventoryItem
    from planning import inventory
    inventory.delete_inventory_item(session, scope.require_own(session, user, InventoryItem,
                                                               item_id))
    session.commit()
    return Response(status_code=204)


def _bag_kind(kind: str) -> str:
    from app.trips.packing_settings import BAG_KINDS
    if kind not in dict(BAG_KINDS):
        raise HTTPException(status_code=422, detail="kind: not a known choice")
    return kind


@router.get("/me/bags", response_model=list[BagOut])
def api_my_bags(user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Your bags (retired ones are left out)."""
    from app.models import Bag
    from app.trips.packing_settings import _own
    return [_bag_out(b) for b in _own(session, Bag, user).filter(Bag.enabled.is_(True))
            .order_by(Bag.label).all()]


@router.post("/me/bags", response_model=BagOut, status_code=201)
def api_add_bag(body: BagIn, user=Depends(authn.current_user),
                session: Session = Depends(get_session)):
    from app.models import Bag
    label = body.label.strip()[:64]
    if not label:
        raise HTTPException(status_code=422, detail="label: can't be blank")
    bag = Bag(user_id=user.id, label=label, kind=_bag_kind(body.kind),
              capacity=(body.capacity or "").strip()[:32] or None)
    session.add(bag)
    session.commit()
    return _bag_out(bag)


@router.patch("/me/bags/{bag_id}", response_model=BagOut)
def api_patch_bag(bag_id: str, body: BagPatch, user=Depends(authn.current_user),
                  session: Session = Depends(get_session)):
    """Change a bag; only the fields you send change. `capacity_l` in the reply
    says what the bag fit reads from `capacity` (D-232)."""
    from app import scope
    from app.models import Bag
    bag = scope.require_own(session, user, Bag, bag_id)
    sent = body.model_dump(exclude_unset=True)
    if (sent.get("label") or "").strip():
        bag.label = sent["label"].strip()[:64]
    if sent.get("kind") is not None:
        bag.kind = _bag_kind(sent["kind"])
    if "capacity" in sent:
        bag.capacity = (sent["capacity"] or "").strip()[:32] or None
    session.commit()
    return _bag_out(bag)


@router.delete("/me/bags/{bag_id}", status_code=204)
def api_retire_bag(bag_id: str, user=Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """Retire a bag, as the web's Remove does: packing lines that went in it keep
    its name, so it's hidden rather than deleted."""
    from app import scope
    from app.models import Bag
    scope.require_own(session, user, Bag, bag_id).enabled = False
    session.commit()
    return Response(status_code=204)


@router.get("/me/packing-templates")
def api_my_templates(user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Your packing templates, and the types you can still create (`free_types`:
    one of each, except `custom`, SPEC-5 §6.5, D-230)."""
    from app.models import PackingTemplate
    from app.trips.packing_settings import _free_types, _own
    rows = _own(session, PackingTemplate, user).order_by(PackingTemplate.name).all()
    return {"templates": [_template_out(session, t) for t in rows],
            "free_types": [{"key": t["key"], "label": t["label"]}
                           for t in _free_types(session, user)]}


@router.get("/me/packing-templates/suggest")
def api_suggest_template(type: str, user=Depends(authn.current_user),
                         session: Session = Depends(get_session)):
    """What a new template of this type would start with: your matching
    inventory, pre-ticked as on the web. It only proposes; nothing is saved."""
    from planning import catalog, inventory
    from app.models import InventoryItem
    from app.trips.packing_settings import _own, _types
    t = _types().get(type)
    if t is None:
        raise HTTPException(status_code=422, detail="type: not a known choice")
    owned = _own(session, InventoryItem, user).all()
    ids = inventory.pretick(t, owned, catalog.items(session))
    return {"type_key": type, "name": t.get("label", type),
            "items": [{"inventory_item_id": r.id, "quantity": None}
                      for r in sorted(owned, key=lambda r: r.label) if r.id in ids]}


@router.post("/me/packing-templates", status_code=201)
def api_add_template(body: TemplateIn, user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Save a new template with its items (each must be in your inventory)."""
    from app.models import PackingTemplate
    from app.trips.packing_settings import _free_types, _types, set_template_lines
    if body.type_key not in _types():
        raise HTTPException(status_code=422, detail="type_key: not a known choice")
    if body.type_key not in {t["key"] for t in _free_types(session, user)}:
        raise HTTPException(status_code=409,
                            detail="You already have a template of that type: edit it instead.")
    keyword = (body.keyword or "").strip()[:64]
    if body.type_key == "custom" and not keyword:
        raise HTTPException(status_code=422, detail="A custom template needs a keyword.")
    lines = _check_lines(session, user, body.items)
    tpl = PackingTemplate(user_id=user.id, type_key=body.type_key,
                          name=(body.name or "").strip()[:128] or _types()[body.type_key]["label"],
                          keyword=keyword if body.type_key == "custom" else None)
    session.add(tpl)
    session.flush()
    set_template_lines(session, user, tpl, lines)
    session.commit()
    return _template_out(session, tpl)


@router.get("/me/packing-templates/{template_id}")
def api_my_template(template_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    from app import scope
    from app.models import PackingTemplate
    return _template_out(session, scope.require_own(session, user, PackingTemplate, template_id))


@router.patch("/me/packing-templates/{template_id}")
def api_patch_template(template_id: str, body: TemplatePatch, user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    """Rename a template, change a custom one's keyword, or (with `items`)
    replace its lines. Fields you leave out keep their value."""
    from app import scope
    from app.models import PackingTemplate
    from app.trips.packing_settings import set_template_lines
    tpl = scope.require_own(session, user, PackingTemplate, template_id)
    sent = body.model_dump(exclude_unset=True)
    if (sent.get("name") or "").strip():
        tpl.name = sent["name"].strip()[:128]
    if tpl.type_key == "custom" and (sent.get("keyword") or "").strip():
        tpl.keyword = sent["keyword"].strip()[:64]
    if body.items is not None:
        set_template_lines(session, user, tpl, _check_lines(session, user, body.items))
    session.commit()
    return _template_out(session, tpl)


@router.delete("/me/packing-templates/{template_id}", status_code=204)
def api_delete_template(template_id: str, user=Depends(authn.current_user),
                        session: Session = Depends(get_session)):
    """Delete a template; the inventory items in it stay."""
    from app import scope
    from app.models import PackingTemplate
    from planning import inventory
    inventory.delete_template(session, scope.require_own(session, user, PackingTemplate,
                                                         template_id))
    session.commit()
    return Response(status_code=204)


# --------------------------------------------------------------------------- research kits (4.5)
def _kit_out(kit, full: bool = False) -> dict:
    out = {"slug": kit.slug, "name": kit.name, "title": kit.title,
           "description": kit.description,
           "mcp_prompt": "research_" + kit.slug.replace("-", "_"),
           "download": f"/api/v1/research-kits/{kit.slug}.zip"}
    if full:
        out["skill_md"] = kit.text
    return out


@router.get("/research-kits")
def api_research_kits(user=Depends(authn.current_user)):
    """Reusable agent instructions that research part of a trip and save it
    to Discover over MCP (also served as MCP prompts)."""
    from app import research_kits
    return [_kit_out(k) for k in research_kits.all_kits()]


@router.get("/research-kits/{slug}.zip")
def api_research_kit_zip(slug: str, user=Depends(authn.current_user)):
    """The kit as a skill zip, to add to an agent that takes skills."""
    from fastapi import Response
    from app import research_kits
    kit = research_kits.get(slug)
    if not kit:
        raise HTTPException(404, "No such research kit")
    return Response(research_kits.zip_bytes(kit), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{kit.name}.zip"'})


@router.get("/research-kits/{slug}")
def api_research_kit(slug: str, user=Depends(authn.current_user)):
    from app import research_kits
    kit = research_kits.get(slug)
    if not kit:
        raise HTTPException(404, "No such research kit")
    return _kit_out(kit, full=True)


# --------------------------------------------------------------------------- skills (5.1, D-262)
def _skill_out(kit) -> dict:
    from app import mcp_skills
    return {"slug": kit.slug, "name": kit.name, "title": kit.title,
            "description": kit.description, "kind": kit.kind,
            # Only research kits are prompts; guides are skills and zips (D-262).
            "mcp_prompt": ("research_" + kit.slug.replace("-", "_")
                           if kit.kind == "research_kit" else None),
            "mcp_skill": mcp_skills.skill_uri(kit),
            "download": f"/api/v1/skills/{kit.slug}.zip"}


@router.get("/skills")
def api_skills(user=Depends(authn.current_user)):
    """Every skill Run·dere ships, research kits and guides, as Skills over
    MCP serves them, each downloadable as a skill zip."""
    from app import research_kits
    return [_skill_out(k) for k in research_kits.all_skills()]


@router.get("/skills/{slug}.zip")
def api_skill_zip(slug: str, user=Depends(authn.current_user)):
    from fastapi import Response
    from app import research_kits
    kit = research_kits.get_skill(slug)
    if not kit:
        raise HTTPException(404, "No such skill")
    return Response(research_kits.zip_bytes(kit), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{kit.name}.zip"'})


@router.post("/trips/{trip_id}/findings", response_model=FindingOut, status_code=201)
def api_save_finding(trip_id: str, body: FindingIn, request: Request,
                     user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Save an AI agent's research into the caller's own Discover tab. The
    agent is named after the bearer credential used (OAuth app / API token)."""
    from app import oauth
    authz = request.headers.get("authorization", "")
    token = authz[7:].strip() if authz[:7].lower() == "bearer " else ""
    return save_research_finding(session, user, trip_id, body,
                                 agent=oauth.credential_label(session, token))


# ------------------------------------------------------------- Discover controls from the apps (5.1)
# YONDER-411: what the web's Discover tab does to a person's OWN findings and
# rows (4.1: Discover is per person), for the apps. Edit access to the trip, as
# on the web (a view-only share can't run Discover, so it has none); someone
# else's finding or row reads as missing (404), whoever asks. No MCP tools:
# an agent already saves research as drafts (save_research), and editing,
# locking and hiding stay the person's.
class RateIn(BaseModel):
    base: str = Field(description="An ISO 4217 code, e.g. EUR.")
    per: float = Field(gt=0, description="Units of the finding's currency per 1 `base`.")


class FindingEditIn(BaseModel):
    """Send the one field `edit` names in the finding's `edit_kind`: `body`
    (markdown), `summary` (food/events: the city summary), `languages` (codes
    from the vetted list) or `rates` (currency)."""
    model_config = ConfigDict(extra="forbid")
    body: str | None = Field(None, max_length=50_000)
    summary: str | None = Field(None, max_length=20_000)
    languages: list[str] | None = Field(None, max_length=20)
    rates: list[RateIn] | None = Field(None, max_length=20)


class LanguageOptionOut(BaseModel):
    code: str                    # what PATCH …/findings/{fid} `languages` takes
    name: str


@router.get("/discover/languages", response_model=list[LanguageOptionOut])
def api_discover_languages(user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    """The languages a language finding can be edited to (YONDER-429): every
    language with a phrasebook, by name. The same list the web's picker offers
    and the edit checks against. A finding's current choice is its
    `data.languages[].code`."""
    from discover import langdata
    from discover.resolvers.language import supported_languages
    return [LanguageOptionOut(code=c, name=n)
            for c, n in supported_languages(langdata.phrasebook(session))]


class LockIn(BaseModel):
    locked: bool = True


class HideIn(BaseModel):
    hidden: bool = True
    reason: str | None = Field(None, description="not_my_thing (default), closed or "
                                                 "been_there. Only not_my_thing tells "
                                                 "agents it's a dislike.")


def _own_finding(session: Session, user, trip_id: str, fid: str) -> DiscoveryFinding:
    scope.require_trip(session, user, trip_id, edit=True, own=True)
    f = session.get(DiscoveryFinding, fid)
    if f is None or f.trip_id != trip_id or f.user_id != user.id:
        raise HTTPException(status_code=404, detail="finding not found")
    return f


@router.patch("/trips/{trip_id}/findings/{fid}", response_model=FindingOut)
def api_edit_finding(trip_id: str, fid: str, body: FindingEditIn,
                     user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Edit one of your findings, as the web's editor does. Which field it takes
    depends on the topic (see `FindingEditIn`). Editing marks it yours: on a
    lockable topic (plugs, visa, languages) it's then locked, so neither a
    Discover run nor an agent overwrites it."""
    from app.trips.routes import apply_finding_edit, finding_edit_kind
    f = _own_finding(session, user, trip_id, fid)
    kind = finding_edit_kind(f)
    sent = {k for k, v in body.model_dump(exclude_unset=True).items() if v is not None}
    if sent != {kind}:
        raise HTTPException(status_code=422,
                            detail=f"This finding is edited with `{kind}` only.")
    if kind == "languages":
        from discover import langdata
        from discover.resolvers.language import supported_languages
        known = {c for c, _ in supported_languages(langdata.phrasebook(session))}
        bad = [c for c in body.languages if c not in known]
        if bad:
            raise HTTPException(status_code=422,
                                detail=f"languages: not supported: {', '.join(bad)}")
    rates = body.rates or []
    apply_finding_edit(session, f, body=(body.summary if kind == "summary" else body.body) or "",
                       langs=body.languages or [],
                       cur_base=[r.base for r in rates], cur_rate=[str(r.per) for r in rates])
    session.commit()
    return _finding_out(f)


@router.post("/trips/{trip_id}/findings/{fid}/lock", response_model=FindingOut)
def api_lock_finding(trip_id: str, fid: str, body: LockIn,
                     user=Depends(authn.current_user), session: Session = Depends(get_session)):
    """Lock (approve) or unlock one of your findings on a lockable topic (plugs,
    visa, languages). Locked, neither a Discover run nor an agent overwrites it;
    unlocked, it's a draft again and the next run may refresh it. Other topics
    are refreshed on every run: 422."""
    from discover import policy
    f = _own_finding(session, user, trip_id, fid)
    if not policy.is_lockable(f.topic):
        raise HTTPException(status_code=422,
                            detail="This topic can't be locked: it's refreshed on every run.")
    f.status = "approved" if body.locked else "draft"
    session.commit()
    return _finding_out(f)


@router.post("/trips/{trip_id}/findings/{fid}/rerun", response_model=FindingOut)
def api_rerun_finding(trip_id: str, fid: str, user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """Regenerate one of your findings now, as the web's per-topic re-run does:
    live topics (weather, currency) are fetched again and a manual edit is
    replaced. It runs before this returns, as on the web. Not for an ended trip
    (D-157), languages or AI research (a person's pick or an agent's): 409."""
    from discover.runner import TRIP_ENDED_MESSAGE, rerun_finding, trip_has_ended
    from app.trips import routes as tr
    from app.trips import who
    f = _own_finding(session, user, trip_id, fid)
    if trip_has_ended(session.get(Trip, trip_id)):
        raise HTTPException(status_code=409, detail=TRIP_ENDED_MESSAGE)
    if f.topic.startswith("language") or f.topic == "research":
        raise HTTPException(status_code=409, detail="This finding can't be re-run.")
    rerun_finding(session, f, resolve_airport=tr._airport_resolver(), geocoder=tr._photon(),
                  resolvers=tr._resolvers(),
                  base_currencies=tr._base_currencies(who.details(
                      tr._traveler_of(session, user), user.id)))
    session.refresh(f)
    return _finding_out(f)


@router.post("/trips/{trip_id}/discovery-items/{item_id}/hide", response_model=DiscoveryItemOut)
def api_hide_discovery_item(trip_id: str, item_id: str, body: HideIn,
                            user=Depends(authn.current_user),
                            session: Session = Depends(get_session)):
    """Hide one of your Discover rows (or bring it back with `hidden: false`).
    Hidden rows stay hidden when Discover or an agent refreshes the city; "not
    my thing" is what agents read as a dislike (`not_my_thing` on your profile)."""
    from app.models import DiscoveryItem
    from discover import items as disc_items
    scope.require_trip(session, user, trip_id, edit=True, own=True)
    i = session.get(DiscoveryItem, item_id)
    if i is None or i.trip_id != trip_id or i.user_id != user.id:
        raise HTTPException(status_code=404, detail="item not found")
    if body.reason is not None and body.reason not in dict(disc_items.HIDE_REASONS):
        raise HTTPException(status_code=422, detail="reason: not a known choice")
    if body.hidden:
        disc_items.hide(i, body.reason)
    else:
        disc_items.unhide(i)
    session.commit()
    return DiscoveryItemOut(**disc_items.item_dict(i))


# --------------------------------------------------------------------------- journal (SPEC-6)
class JournalOut(BaseModel):
    id: str
    entry_date: str
    captured_at: Instant = None
    # The IANA zone it was written in (D-224): show captured_at in it, so a note
    # reads as the writer's clock did. Null when unknown — use the device's.
    captured_tz: str | None = None
    trip_id: str | None = None
    body: str = ""
    values: dict[str, Any] = {}
    place_lat: float | None = None
    place_lon: float | None = None
    place_label: str | None = None
    place_accuracy_m: float | None = None   # metres (parity with expenses)
    source: str = "api"
    duplicated_from: str | None = None


class JournalCreate(BaseModel):
    entry_date: str | None = None          # day the entry is ABOUT; defaults to today
    captured_at: str | None = None         # device time context (ISO-8601); defaults to now
    captured_tz: str | None = None         # the device's IANA zone, e.g. "Europe/Lisbon" (D-224)
    body: str = ""
    trip_id: str | None = None             # optional attach at create; validated
    values: dict[str, Any] | None = None
    place_lat: float | None = None
    place_lon: float | None = None
    place_label: str | None = None
    place_accuracy_m: float | None = None   # metres (parity with expenses)
    source: str = "api"


class JournalPatch(BaseModel):
    # trip_id is a first-class edit: null DETACHES, a value re-attaches (D-133).
    entry_date: str | None = None
    body: str | None = None
    trip_id: str | None = None
    values: dict[str, Any] | None = None
    place_lat: float | None = None
    place_lon: float | None = None
    place_label: str | None = None
    place_accuracy_m: float | None = None   # metres (parity with expenses)
    attach_trip: bool = False              # set true to apply trip_id (incl. null=detach)


class JournalDuplicate(BaseModel):
    trip_id: str | None = None             # the copy's trip (null = unattached)


def _journal_out(e: JournalEntry) -> JournalOut:
    return JournalOut(
        id=e.id, entry_date=e.entry_date, captured_at=e.captured_at,
        captured_tz=journal_svc.entry_zone(e), trip_id=e.trip_id, body=e.body or "", values=e.values or {},
        place_lat=e.place_lat, place_lon=e.place_lon, place_label=e.place_label,
        place_accuracy_m=e.place_accuracy_m,
        source=e.source or "api", duplicated_from=e.duplicated_from)


@router.post("/journal", response_model=JournalOut, status_code=201)
def api_journal_create(body: JournalCreate, user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    """Create one journal entry owned by the caller. entry_date + captured_at are
    the minimum stamps (defaulted here when omitted); geo is optional (D-142).
    Writes are stateless about connectivity — offline queuing is the mobile
    client's outbox (SPEC-6 D-135), not this endpoint."""
    try:
        e = journal_svc.create_entry(
            session, user, entry_date=body.entry_date, captured_at=body.captured_at,
            body=body.body, trip_id=body.trip_id, values=body.values,
            place_lat=body.place_lat, place_lon=body.place_lon,
            place_label=body.place_label, place_accuracy_m=body.place_accuracy_m,
            source=body.source, captured_tz=body.captured_tz)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _journal_out(e)


@router.get("/journal", response_model=list[JournalOut])
def api_journal_list(trip_id: str | None = None, date_from: str | None = None,
                     date_to: str | None = None, user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """The caller's own entries (own-only, D-134), newest day first. Optionally
    scoped to one trip or an entry_date range."""
    rows = journal_svc.list_entries(session, user, trip_id=trip_id,
                                    date_from=date_from, date_to=date_to)
    return [_journal_out(e) for e in rows]


@router.get("/journal/{entry_id}", response_model=JournalOut)
def api_journal_get(entry_id: str, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    return _journal_out(journal_svc.get_entry(session, user, entry_id))


@router.patch("/journal/{entry_id}", response_model=JournalOut)
def api_journal_update(entry_id: str, body: JournalPatch,
                       user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    """Edit the caller's own entry. To change the trip link set attach_trip=true
    (trip_id null detaches, a value re-attaches) — this makes an explicit intent
    out of the nullable field so a normal patch never accidentally detaches."""
    kw: dict[str, Any] = {}
    if body.entry_date is not None:
        kw["entry_date"] = body.entry_date
    if body.body is not None:
        kw["body"] = body.body
    if body.values is not None:
        kw["values"] = body.values
    if body.place_lat is not None:
        kw["place_lat"] = body.place_lat
    if body.place_lon is not None:
        kw["place_lon"] = body.place_lon
    if body.place_label is not None:
        kw["place_label"] = body.place_label
    if body.place_accuracy_m is not None:
        kw["place_accuracy_m"] = body.place_accuracy_m
    if body.attach_trip:
        kw["trip_id"] = body.trip_id
    try:
        e = journal_svc.update_entry(session, user, entry_id, **kw)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _journal_out(e)


@router.post("/journal/{entry_id}/duplicate", response_model=JournalOut,
             status_code=201)
def api_journal_duplicate(entry_id: str, body: JournalDuplicate,
                          user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Fork an entry to apply the same note to another trip (D-133). The copy is
    independent; `duplicated_from` records the origin."""
    e = journal_svc.duplicate_entry(session, user, entry_id, trip_id=body.trip_id)
    return _journal_out(e)


@router.delete("/journal/{entry_id}", status_code=204)
def api_journal_delete(entry_id: str, user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    journal_svc.delete_entry(session, user, entry_id)
    return None


# --------------------------------------------------------------------------- saved places (YONDER-200)
class SavedPlaceOut(BaseModel):
    id: str
    name: str
    lat: float | None = None
    lon: float | None = None
    address: str | None = None
    category: str | None = None
    activity_type: str
    provider: str
    source_url: str | None = None
    notes: str | None = None
    source: str = "api"
    created_at: Instant = None
    updated_at: Instant = None
    # The Places Library (SPEC-11): what to do there, how much it matters, the visit,
    # and where it is in words (D-214, D-215).
    todo: str | None = None
    priority: str = "someday"              # someday | must
    visited_on: str | None = None          # YYYY-MM-DD
    locality: str | None = None
    region: str | None = None
    country_code: str | None = None        # ISO 3166-1 alpha-2
    continent: str | None = None           # AF AN AS EU NA OC SA
    trip_ids: list[str] = []               # trips it is on (D-212: a place can be on many)
    list_ids: list[str] = []               # the person's lists it is in (D-213)
    # saved | dismissed (a tombstone). `filed` is gone (D-212); older servers sent it.
    status: str = "saved"
    suggested_trip_id: str | None = None   # a hint only: the person confirms before filing
    # What a save just did (POST only): created | revived | duplicate | near_duplicate |
    # removed_earlier (already_filed is no longer sent, D-212). Lets a retrying client
    # tell "added" from "already there".
    outcome: str | None = None


class SavedPlacePatch(BaseModel):
    """Edit a saved place. Only the fields sent change; "" clears a to-do, a visit
    or a locality. A locality sent here wins over any lookup (D-215)."""
    name: str | None = None
    address: str | None = None
    notes: str | None = None
    activity_type: str | None = None
    todo: str | None = None
    priority: str | None = None            # someday | must
    visited_on: str | None = None          # YYYY-MM-DD
    locality: str | None = None
    region: str | None = None
    country_code: str | None = None


class SavedPlaceIn(BaseModel):
    """Save a place. Either a Google/Apple Maps `url` for the server to parse, or
    the details the app already resolved on the phone (MapKit, D-166); anything
    supplied alongside a url overrides what the url yielded."""
    url: str | None = None
    name: str | None = None
    lat: float | None = None
    lon: float | None = None
    address: str | None = None
    category: str | None = None            # MKPointOfInterestCategory or an OSM tag
    provider: str | None = None            # google | apple
    source_url: str | None = None
    notes: str | None = None
    source: str = "api"
    todo: str | None = None                # what to do there (D-214)
    priority: str | None = None            # someday (default) | must
    # Where it is in words, as the phone resolved it (MapKit); else Photon or the
    # offline guess fills it (D-215).
    locality: str | None = None
    region: str | None = None
    country_code: str | None = None
    # Re-add a place the person removed earlier.
    revive: bool = False
    # Sorting it as it's saved (D-236), so a place shared from the phone lands
    # where it belongs in one call. The app maps its own categories to a kind.
    activity_type: str | None = None       # a new or revived place only; never replaces one
    list_ids: list[str] | None = None      # the caller's lists to put it in, as well as any it's in


class SavedPlaceBatchIn(BaseModel):
    """Save a list of places in one call (a Google list, a Takeout export). Safe to
    send twice: each place is saved at most once, and anything filed or removed
    earlier is skipped and reported."""
    places: list[SavedPlaceIn]
    dry_run: bool = False                  # report what each would do; write nothing
    enrich: bool = False                   # Photon address/category; small batches only
    revive: bool = False
    allow_near_duplicates: bool = False    # also add a same-name place within 150 m


class SavedPlaceBatchResult(BaseModel):
    index: int
    outcome: str                           # created | revived | duplicate | near_duplicate |
                                           # already_filed | removed_earlier | error
    id: str | None = None
    name: str | None = None
    existing_status: str | None = None
    error: str | None = None


class SavedPlaceBatchOut(BaseModel):
    dry_run: bool
    counts: dict[str, int]
    results: list[SavedPlaceBatchResult]


class SavedPlaceFileIn(BaseModel):
    """File a saved place to a trip as a timeline activity. All optional: with no
    date it lands undated (sorts last) to be scheduled later."""
    starts_at: str | None = None           # YYYY-MM-DD or YYYY-MM-DDTHH:MM local
    activity_type: str | None = None       # override the category's suggestion
    notes: str | None = None
    traveler_ids: list[int] | None = None  # None/[] = everyone on the trip
    propose: bool = False                  # D-253: starts_at is proposed, not firm


def _place_out(p, suggested_trip_id: str | None = None, outcome: str | None = None, *,
               trip_ids: list[str] | None = None, list_ids: list[str] | None = None,
               session: Session | None = None) -> SavedPlaceOut:
    """One place for the API. Pass `trip_ids`/`list_ids` from a bulk lookup when
    listing many; with only a `session`, they are looked up for this one."""
    if session is not None and trip_ids is None:
        trip_ids = places_svc.filings_for(session, [p.id]).get(p.id, [])
        list_ids = places_svc.lists_for(session, [p.id]).get(p.id, [])
    from app import places_geo
    return SavedPlaceOut(
        id=p.id, name=p.name, lat=p.lat, lon=p.lon, address=p.address,
        category=p.category, activity_type=p.activity_type, provider=p.provider,
        source_url=p.source_url, notes=p.notes, source=p.source, created_at=p.created_at,
        updated_at=p.updated_at, todo=p.todo, priority=p.priority or "someday",
        visited_on=p.visited_on, locality=p.locality, region=p.region,
        country_code=p.country_code, continent=places_geo.continent_of(p.country_code),
        trip_ids=trip_ids or [], list_ids=list_ids or [],
        status=places_svc.SAVED if p.status == places_svc.FILED else p.status,
        suggested_trip_id=suggested_trip_id, outcome=outcome)


@router.post("/places", response_model=SavedPlaceOut, status_code=201)
def api_place_save(body: SavedPlaceIn, response: Response, user=Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """Save a place for the caller. Safe to repeat or retry (an offline outbox, a
    double tap): 201 when it was added, 200 when it was already there or had been
    filed or removed, with `outcome` saying which. `activity_type` and `list_ids`
    sort it as it's saved (D-236)."""
    _check_sorting(session, user, [body])
    try:
        place, outcome = places_svc.save(
            session, user, url=body.url, name=body.name, lat=body.lat, lon=body.lon,
            address=body.address, category=body.category, provider=body.provider,
            source_url=body.source_url, notes=body.notes, source=body.source,
            enrich=True, revive=body.revive, todo=body.todo, priority=body.priority,
            locality=body.locality, region=body.region, country_code=body.country_code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if outcome not in (places_svc.CREATED, places_svc.REVIVED):
        response.status_code = 200
    if place.status != places_svc.DISMISSED:
        _sort_saved(session, user, place.id, outcome, body)
        session.refresh(place)
    suggested = (places_svc.suggest_trip(session, fileable_trips(session, user), place)
                 if place.status != places_svc.DISMISSED else None)
    return _place_out(place, suggested, outcome, session=session)


def _check_sorting(session: Session, user, items: list[SavedPlaceIn]) -> None:
    """Refuse a save that names a list that isn't the caller's, or a kind that
    doesn't exist, before anything is saved (D-236)."""
    from app.trips import types as activity_types
    for item in items:
        for list_id in item.list_ids or []:
            places_svc.require_list(session, user, list_id)
        if item.activity_type and activity_types.get_type(item.activity_type).key \
                != item.activity_type:
            raise HTTPException(400, f"unknown activity_type: {item.activity_type}")


def _sort_saved(session: Session, user, place_id: str, outcome: str,
                item: SavedPlaceIn) -> None:
    """Apply a save's `activity_type` and `list_ids` (D-236). The kind is set only
    on a place this save added or brought back: one already saved keeps the kind
    the person may have chosen (YONDER-314). Lists are added to, never replaced,
    so saving a place again into another list keeps it in the first."""
    if item.activity_type and outcome in (places_svc.CREATED, places_svc.REVIVED):
        places_svc.update_place(session, user, place_id, activity_type=item.activity_type)
    if item.list_ids:
        on = places_svc.lists_for(session, [place_id]).get(place_id, [])
        places_svc.set_lists(session, user, place_id, on + item.list_ids)


@router.post("/places/batch", response_model=SavedPlaceBatchOut)
def api_place_batch(body: SavedPlaceBatchIn, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Save many places in one call. Each item is judged and committed on its own:
    a bad item is reported, not fatal, and sending the same list again adds
    nothing. Use `dry_run` first to see what would happen."""
    return save_batch(session, user, body, source="api")


class PlaceImportRow(BaseModel):
    line: int = Field(description="The row's line in the file (the header is line 1).")
    outcome: str = Field(description="created, revived, duplicate, near_duplicate, "
                                     "already_filed, removed_earlier or error.")
    id: str | None = None
    name: str | None = None
    list: str | None = Field(None, description="The list it joins (or would join).")
    existing_status: str | None = None
    error: str | None = None


class PlaceImportList(BaseModel):
    name: str
    id: str | None = Field(None, description="None on a dry run for a list it would make.")
    outcome: str = Field(description="created, would_create or existing.")


class PlaceImportOut(BaseModel):
    dry_run: bool
    rows: int
    counts: dict[str, int]
    results: list[PlaceImportRow]
    lists: list[PlaceImportList]
    warnings: list[str]


@router.post("/places/import", response_model=PlaceImportOut)
def api_place_import(file: UploadFile = File(..., description="A Run·dere places CSV (D-243)."),
                     dry_run: bool = Form(False), user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Import places from a CSV file: a header row naming the columns (`name`,
    `url`, `address`, `lat`, `lon`, `list`, `kind`, `notes`, `todo`, `priority`,
    `country`), then one place per row (SPEC-11 D-243). Up to 2 MB and 5,000
    rows. Each row is judged on its own, importing the same file again adds
    nothing, and `dry_run` writes nothing, not even a list. The file isn't kept."""
    from app import places_import
    data = file.file.read(places_import.MAX_BYTES + 1)
    try:
        return places_import.run(session, user, data, dry_run=dry_run)
    except places_import.UnreadableFile as exc:
        raise HTTPException(400, str(exc))


def save_batch(session: Session, user, body: SavedPlaceBatchIn, *, source: str) -> dict:
    """Save a batch and sort each saved place by its `activity_type` and `list_ids`
    (D-236). Shared by the API and MCP so both honour every field they accept."""
    _check_sorting(session, user, body.places)
    try:
        out = places_svc.save_many(
            session, user, [p.model_dump() for p in body.places], dry_run=body.dry_run,
            enrich=body.enrich, revive=body.revive,
            allow_near_duplicates=body.allow_near_duplicates, source=source)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not body.dry_run:
        for r in out["results"]:
            if r.get("id") and r["outcome"] in _SORTABLE:
                _sort_saved(session, user, r["id"], r["outcome"], body.places[r["index"]])
    return out


# A batch item that ended up as a live place in the library; the rest weren't saved.
_SORTABLE = ("created", "revived", "duplicate", "near_duplicate")


def fileable_trips(session: Session, user) -> list:
    """The trips this person can file a saved place into (the same filing rule as
    captures, scope.filing_trip_filter)."""
    return session.query(Trip).filter(scope.filing_trip_filter(session, user)).all()


class PlaceSuggestionOut(BaseModel):
    kind: str = Field(description="chip, kind, list, city or country.")
    label: str = Field(description="What to show, e.g. \"Restaurant\" or \"Lisbon, Portugal\".")
    insert: str = Field(description="The text that replaces q[start:end], e.g. "
                                    "`list:\"Date night\"`.")
    count: int | None = Field(None, description="How many of the caller's places it "
                                                "matches; none for a chip.")
    complete: bool = Field(description="Add a space after it; false for a chip that "
                                       "still wants its value, like `kind:`.")


class PlaceSuggestOut(BaseModel):
    start: int
    end: int
    items: list[PlaceSuggestionOut]


@router.get("/places/suggest", response_model=PlaceSuggestOut)
def api_place_suggest(q: Annotated[str, Query(max_length=500,
                                              description="The search box as typed.")] = "",
                      cursor: Annotated[int | None, Query(
                          ge=0, description="Where the caret is in q; the end when omitted.")] = None,
                      user=Depends(authn.current_user),
                      session: Session = Depends(get_session)):
    """Suggestions for the Places search box as the person types (SPEC-11, D-235):
    the place kinds after `kind:`, the caller's own lists after `list:`, the
    cities and countries they've saved after `city:` and `country:`, and the
    chips themselves before a colon. Replace `q[start:end]` with an item's
    `insert`, then a space when it's `complete`. Own-only (D-166)."""
    return places_svc.suggest(session, user, q, cursor)


@router.get("/places", response_model=list[SavedPlaceOut])
def api_place_list(user=Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """The caller's library, newest first, each with a suggested trip, the trips
    it is on and the lists it is in."""
    trips = fileable_trips(session, user)
    rows = places_svc.list_places(session, user)
    ids = [p.id for p in rows]
    on, inl = places_svc.filings_for(session, ids), places_svc.lists_for(session, ids)
    return [_place_out(p, places_svc.suggest_trip(session, trips, p),
                       trip_ids=on.get(p.id, []), list_ids=inl.get(p.id, []))
            for p in rows]


@router.patch("/places/{place_id}", response_model=SavedPlaceOut)
def api_place_update(place_id: str, body: SavedPlacePatch,
                     user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Edit a saved place. A changed address places the pin when the place has
    none (a street-level match only; nothing changes when there's no geocoder)."""
    fields = body.model_dump(exclude_unset=True)
    try:
        p = places_svc.update_place(session, user, place_id, **fields)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if any(k in fields for k in places_svc.ADDRESS_FIELDS):
        places_svc.pin_from_address(session, user, place_id)
        session.refresh(p)
    return _place_out(p, places_svc.suggest_trip(session, fileable_trips(session, user), p),
                      session=session)


@router.delete("/places/{place_id}", status_code=204)
def api_place_delete(place_id: str, user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    places_svc.delete_place(session, user, place_id)
    return None


class PlaceListOut(BaseModel):
    """One of the caller's lists (D-213)."""
    id: str
    name: str
    emoji: str | None = None
    description: str | None = None
    position: int = 0
    count: int = Field(0, description="How many library places it holds.")
    created_at: Instant = None
    updated_at: Instant = None


class PlaceListIn(BaseModel):
    name: str
    emoji: str | None = None
    description: str | None = None


class PlaceListPatch(BaseModel):
    """Only the fields sent change. Lists are shown by `position`, then age."""
    name: str | None = None
    emoji: str | None = None
    description: str | None = None
    position: int | None = None


class PlaceListsIn(BaseModel):
    list_ids: list[str] = Field(description="Every list the place should be in; "
                                            "[] takes it out of them all.")


def _list_out(lst, count: int) -> PlaceListOut:
    return PlaceListOut(id=lst.id, name=lst.name, emoji=lst.emoji,
                        description=lst.description, position=lst.position or 0,
                        count=count, created_at=lst.created_at, updated_at=lst.updated_at)


def _one_list_out(session: Session, user, list_id: str) -> PlaceListOut:
    for lst, n in places_svc.lists(session, user):
        if lst.id == list_id:
            return _list_out(lst, n)
    raise HTTPException(404, "list not found")


@router.get("/places/lists", response_model=list[PlaceListOut])
def api_place_lists(user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """The caller's lists in their order, each with how many places it holds. A
    place's `list_ids` point here. Own-only (D-166, D-213): nobody else's lists
    ever appear, admins' included."""
    return [_list_out(lst, n) for lst, n in places_svc.lists(session, user)]


@router.post("/places/lists", response_model=PlaceListOut, status_code=201)
def api_place_list_create(body: PlaceListIn, user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """A new list, at the end of the caller's lists."""
    try:
        lst = places_svc.create_list(session, user, name=body.name, emoji=body.emoji,
                                     description=body.description)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _one_list_out(session, user, lst.id)


@router.patch("/places/lists/{list_id}", response_model=PlaceListOut)
def api_place_list_update(list_id: str, body: PlaceListPatch,
                          user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Rename a list, change its emoji or description, or move it (`position`)."""
    try:
        places_svc.update_list(session, user, list_id, **body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return _one_list_out(session, user, list_id)


@router.delete("/places/lists/{list_id}", status_code=204)
def api_place_list_delete(list_id: str, user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Delete a list. Its places stay in the library (D-213)."""
    places_svc.delete_list(session, user, list_id)
    return None


@router.put("/places/{place_id}/lists", response_model=SavedPlaceOut)
def api_place_set_lists(place_id: str, body: PlaceListsIn,
                        user=Depends(authn.current_user),
                        session: Session = Depends(get_session)):
    """Sort a place: make the lists it's in exactly `list_ids` (D-236). Safe to
    repeat. Every list must be the caller's; one that isn't 404s and nothing
    changes. A place in no list and on no trip is Unsorted."""
    places_svc.set_lists(session, user, place_id, body.list_ids)
    p = places_svc.require_place(session, user, place_id)
    return _place_out(p, places_svc.suggest_trip(session, fileable_trips(session, user), p),
                      session=session)


def file_place(session: Session, user, place_id: str, trip_id: str,
               body: SavedPlaceFileIn) -> ActivityOut:
    """File a saved place to a trip: creates the timeline activity and records the
    filing. The place stays in the library and can go onto other trips (SPEC-11
    D-212). Needs edit access to the trip; the activity is undated unless
    `starts_at` is given. Filing it onto the same trip twice is a 409. Shared by
    the API, MCP and the web page."""
    place = places_svc.require_place(session, user, place_id)
    trip = scope.require_trip(session, user, trip_id, edit=True)
    atype, values = places_svc.activity_for(place, body.activity_type, body.notes)
    t = _activity_type_or_400(atype)
    if body.starts_at:
        import re
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?", body.starts_at):
            raise HTTPException(400, "starts_at must be YYYY-MM-DD or YYYY-MM-DDTHH:MM")
        if not body.propose:
            values["when"] = body.starts_at
    from app.trips.enrich import prepare_activity
    values, geo = prepare_activity(t.key, values, session=session, trip_id=trip.id)
    a = TripActivity(trip_id=trip.id, type=t.key, values=values, geo=geo,
                     starts_at=values.get("when") or "")
    if body.propose and body.starts_at:
        _propose_or_400(a, body.starts_at, None, user)
    session.add(a)
    session.flush()
    # One filing per place per trip, backed by a unique index: of two requests
    # filing it at once (a double tap, a retry) exactly one wins (D-212).
    if not places_svc.record_filing(session, place, trip.id, a.id):
        session.rollback()
        raise HTTPException(409, "this place is already on that trip")
    tagged = _set_activity_travelers(session, a, body.traveler_ids or [])
    session.commit()
    session.refresh(a)
    return _editor_out(session, a, tagged)


@router.post("/places/{place_id}/file/{trip_id}", response_model=ActivityOut,
             status_code=201)
def api_place_file(place_id: str, trip_id: str, body: SavedPlaceFileIn,
                   user=Depends(authn.current_user),
                   session: Session = Depends(get_session)):
    """File a saved place to a trip (see `file_place`)."""
    return file_place(session, user, place_id, trip_id, body)


# --------------------------------------------------------------------------- expenses
# SPEC-10 (YONDER-172, D-173–D-177). Trip sharing applies (D-174): reading needs
# view access, every write needs edit access, and inside that a cost is visible
# only to the travellers on it and whoever entered it (D-183) — anything else
# 404s like a missing one. Rules live in app/expenses.py.

class ExpenseShareOut(BaseModel):
    traveler_id: int
    name: str = ""
    amount: str                            # in the expense's currency


class ExpenseCommentOut(BaseModel):
    """A comment on an actual expense (D-185)."""
    id: str
    author_id: str | None = None
    author_name: str = ""
    body: str
    created_at: Instant = None
    mine: bool = False                     # the caller wrote it (and can delete it)


class ExpenseOut(BaseModel):
    id: str
    trip_id: str
    kind: str                              # expense | settlement
    title: str
    amount: str                            # decimal string, e.g. "42.50"
    currency: str
    rate: str | None = None                # trip currency per 1 unit; None = unconverted
    rate_source: str | None = None         # same | entered | frankfurter | discover
    rate_date: str | None = None           # the day the rate is for (D-195)
    amount_in_trip_currency: str | None = None
    spent_on: str | None = None
    payer_id: int
    payer_name: str = ""
    split: str                             # equal | exact
    shares: list[ExpenseShareOut]
    category: str
    activity_id: str | None = None
    budget_item_id: str | None = None      # the planned item it fulfils (D-181)
    notes: str | None = None
    owner_id: str | None = None
    created_at: Instant = None
    comments: list[ExpenseCommentOut] = []  # the discussion, oldest first (D-185)
    # Where it was logged (YONDER-212). Visible exactly where the expense is (D-183).
    place_lat: float | None = None
    place_lon: float | None = None
    place_label: str | None = None
    place_accuracy_m: float | None = None


class BudgetItemOut(BaseModel):
    """A planned cost (D-178/D-179/D-184): one estimated amount for the travellers
    tagged on it — never multiplied by people or days. `total` is it in the trip
    currency."""
    id: str
    trip_id: str
    title: str
    category: str
    amount: str                            # the estimate, in `currency`
    currency: str
    traveler_ids: list[int] = []           # who it's for (D-184)
    traveler_names: list[str] = []
    start_date: str | None = None          # when it applies, if not the whole trip
    end_date: str | None = None
    total: str | None = None               # in the trip currency; None = no rate
    rate: str | None = None
    rate_source: str | None = None
    rate_date: str | None = None           # D-195
    status: str                            # draft (an agent's suggestion) | kept
    place_key: str | None = None
    activity_id: str | None = None
    notes: str | None = None
    sources: list[dict] = []
    source: str = "api"                    # … | capture (D-263: from a booking)
    due_on: str | None = None              # D-263: when a booking's balance is due
    actual: str = "0"                      # actuals logged against it (trip currency)
    owner_id: str | None = None
    # D-252: planned for a pure proposal, so shown but left out of every total.
    proposed: bool = False
    cancelled: bool = False     # D-268: planned for a cancelled item; not in the totals


class CategoryPlanOut(BaseModel):
    category: str
    planned: str                           # kept planned items
    drafts: str                            # agents' suggestions not kept yet
    actual: str                            # actual expenses


class TravelerPlanOut(BaseModel):
    """One traveller's budget beside their share of what was spent (D-184)."""
    traveler_id: int
    name: str = ""
    planned: str
    actual: str


class PlanOut(BaseModel):
    """The budget beside what was actually spent (D-181). Only `actual` is the
    trip's real cost; settle-up uses actual expenses alone (D-178)."""
    people: int
    days: int | None = None                # None = the trip has no dates yet
    planned: str
    drafts: str
    actual: str
    items: list[BudgetItemOut]
    by_category: list[CategoryPlanOut]
    by_traveler: list[TravelerPlanOut] = []
    unconverted: list[str] = []


class BalanceOut(BaseModel):
    traveler_id: int
    name: str = ""
    paid: str                              # expenses they paid (trip currency)
    share: str                             # their part of all expenses
    net: str                               # + is owed money, − owes money


class TransferOut(BaseModel):
    from_id: int
    from_name: str = ""
    to_id: int
    to_name: str = ""
    amount: str


class ExpensesOut(BaseModel):
    currency: str | None = None            # the trip's balance currency (None = no expenses yet)
    total: str                             # trip spend, settlements excluded
    expenses: list[ExpenseOut]
    balances: list[BalanceOut]
    transfers: list[TransferOut]           # the suggested settle-up payments
    unconverted: list[str] = []            # expense ids with no rate (left out of balances)
    categories: list[str] = list(expenses_svc.CATEGORIES)
    plan: PlanOut | None = None            # the planned budget (D-178)
    # The currency picker's order (YONDER-213): destination first, then yours,
    # the trip's and those already used; list every other code after these.
    suggested_currencies: list[str] = []
    default_currency: str | None = None    # what a new expense starts in
    # On a trip from another server (`hosted_on`, D-298): how many more of the caller's
    # costs there are than `expenses` holds. The totals and balances include them.
    unlisted: int = 0


class ExpenseIn(BaseModel):
    """Record an expense. `traveler_ids` is who it's split equally between
    ([]/omitted = everyone on the trip); for `split: "exact"` send `shares`
    ({traveler_id: amount}) adding up to `amount`. Leave `rate` blank to use the
    trip's rate for that day (D-195); give it to override."""
    amount: str
    currency: str
    payer_id: int
    title: str = ""
    spent_on: str | None = None            # YYYY-MM-DD
    split: str = "equal"
    traveler_ids: list[int] | None = None
    shares: dict[int, str] | None = None
    category: str = "other"
    rate: str | None = None
    activity_id: str | None = None
    budget_item_id: str | None = None      # log it against a planned item (D-181)
    notes: str | None = None
    source: str = "api"
    # Where it was logged (YONDER-212): the app captures it; optional everywhere.
    place_lat: float | None = None
    place_lon: float | None = None
    place_label: str | None = None
    place_accuracy_m: float | None = None


class ExpensePatch(BaseModel):
    """Edit an expense. Only the fields sent change; changing amount, currency or
    split recomputes the shares. `activity_id: ""` unlinks the timeline item."""
    amount: str | None = None
    currency: str | None = None
    payer_id: int | None = None
    title: str | None = None
    spent_on: str | None = None
    split: str | None = None
    traveler_ids: list[int] | None = None
    shares: dict[int, str] | None = None
    category: str | None = None
    rate: str | None = None
    activity_id: str | None = None
    budget_item_id: str | None = None      # "" unlinks
    notes: str | None = None
    # Replaces the stored location as a whole; send nulls to clear it.
    place_lat: float | None = None
    place_lon: float | None = None
    place_label: str | None = None
    place_accuracy_m: float | None = None


class BudgetItemIn(BaseModel):
    """Plan a cost for the travellers it's for (`traveler_ids`; your own entry
    defaults to you, research must name them). `amount` is the one estimated
    amount for them — a room for two is one cost; nothing is multiplied (D-179).
    `start_date`–`end_date` say when it applies, if not the whole trip."""
    amount: str
    currency: str
    title: str = ""
    category: str = "other"
    traveler_ids: list[int] | None = None
    start_date: str | None = None
    end_date: str | None = None
    rate: str | None = None
    place_key: str | None = None
    activity_id: str | None = None
    notes: str | None = None
    sources: list[dict] | None = None
    source: str = "api"


class BudgetItemPatch(BaseModel):
    """Edit a planned item; editing an agent's draft keeps it. `status: "kept"`
    keeps a draft as it is."""
    amount: str | None = None
    currency: str | None = None
    title: str | None = None
    category: str | None = None
    traveler_ids: list[int] | None = None
    start_date: str | None = None          # "" clears it
    end_date: str | None = None
    rate: str | None = None
    place_key: str | None = None
    activity_id: str | None = None
    notes: str | None = None
    status: str | None = None


class BudgetBatchIn(BaseModel):
    """An agent's budget research (the trip-budget research kit, D-180). Every
    item lands as a draft; `replace` first drops your earlier drafts in the same
    categories. Kept items are never touched."""
    items: list[BudgetItemIn]
    replace: bool = True


class SettlementIn(BaseModel):
    """`from_id` paid `to_id` back. Currency defaults to the trip's."""
    from_id: int
    to_id: int
    amount: str
    currency: str | None = None
    spent_on: str | None = None
    rate: str | None = None
    notes: str | None = None
    source: str = "api"


class ExpenseCurrencyIn(BaseModel):
    currency: str


class ExpenseCommentIn(BaseModel):
    body: str


class RateRefreshOut(BaseModel):
    rate: TripRateOut
    applied: list[str] = []                # your costs that had no rate and now do


def _comments_out(comments, user, users: dict[str, str]) -> list[ExpenseCommentOut]:
    me = getattr(user, "id", None)
    return [ExpenseCommentOut(id=c.id, author_id=c.author_id,
                              author_name=users.get(c.author_id or "", ""), body=c.body,
                              created_at=c.created_at,
                              mine=c.author_id is not None and c.author_id == me)
            for c in comments]


def _user_names(session: Session, ids) -> dict[str, str]:
    """Comment authors by name: their traveller's display name, else username."""
    from app.models import User
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    users = session.query(User).filter(User.id.in_(ids)).all()
    tnames = expenses_svc.names(session, [u.traveler_id for u in users if u.traveler_id])
    return {u.id: tnames.get(u.traveler_id) or u.username for u in users}


def _expense_out(e, shares, nm: dict[int, str], trip_currency: str | None,
                 comments=None) -> ExpenseOut:
    return ExpenseOut(
        id=e.id, trip_id=e.trip_id, kind=e.kind, title=e.title, amount=e.amount,
        currency=e.currency, rate=e.rate, rate_source=e.rate_source, rate_date=e.rate_date,
        amount_in_trip_currency=expenses_svc.converted(e, trip_currency),
        spent_on=e.spent_on, payer_id=e.payer_id,
        payer_name=nm.get(e.payer_id, ""), split=e.split,
        shares=[ExpenseShareOut(traveler_id=s.traveler_id, name=nm.get(s.traveler_id, ""),
                                amount=s.amount) for s in shares],
        category=e.category, activity_id=e.activity_id, budget_item_id=e.budget_item_id,
        notes=e.notes, owner_id=e.owner_id, created_at=e.created_at,
        comments=comments or [], place_lat=e.place_lat, place_lon=e.place_lon,
        place_label=e.place_label, place_accuracy_m=e.place_accuracy_m)


def _one_expense_out(session: Session, trip: Trip, e, user=None) -> ExpenseOut:
    shares = expenses_svc.shares_of(session, e.id)
    nm = expenses_svc.names(session, [e.payer_id, *[s.traveler_id for s in shares]])
    cs = expenses_svc.comments_of(session, [e.id]).get(e.id, [])
    users = _user_names(session, [c.author_id for c in cs])
    return _expense_out(e, shares, nm, trip.expense_currency, _comments_out(cs, user, users))


def expenses_overview(session: Session, trip: Trip, user=None) -> ExpensesOut:
    """What `user` can see of the trip's costs (D-183): the expenses they're on
    or entered, balances and suggested payments from those, and their plan. On a trip
    from another server, what that server sent of it."""
    from app import linked_trips
    if (sent := linked_trips.costs(session, user, trip)) is not None:
        return _hosted_expenses(session, trip, sent)
    rows, smap = expenses_svc.visible_expenses(session, trip, user)
    summ = expenses_svc.summarize(session, trip, user, (rows, smap))
    cmap = expenses_svc.comments_of(session, [e.id for e in rows])
    users = _user_names(session, [c.author_id for cs in cmap.values() for c in cs])
    ids = {*summ.net, *[e.payer_id for e in rows],
           *[s.traveler_id for ss in smap.values() for s in ss]}
    nm = expenses_svc.names(session, ids)

    def f(d):
        return format(d.normalize(), "f") if d else "0"
    return ExpensesOut(
        currency=summ.currency, total=f(summ.total),
        expenses=[_expense_out(e, smap.get(e.id, []), nm, summ.currency,
                               _comments_out(cmap.get(e.id, []), user, users)) for e in rows],
        balances=[BalanceOut(traveler_id=t, name=nm.get(t, ""),
                             paid=f(summ.paid.get(t)), share=f(summ.share.get(t)),
                             net=f(summ.net.get(t)))
                  for t in sorted(summ.net)],
        transfers=[TransferOut(from_id=a, from_name=nm.get(a, ""), to_id=b,
                               to_name=nm.get(b, ""), amount=f(amt))
                   for a, b, amt in summ.transfers],
        unconverted=summ.unconverted,
        plan=plan_out(session, trip, user, rows),
        suggested_currencies=expenses_svc.suggested_currencies(session, trip, user),
        default_currency=expenses_svc.default_currency(session, trip, user))


LEFT_THE_TRIP = "Someone no longer on the trip"


def _hosted_expenses(session: Session, trip: Trip, sent: dict) -> ExpensesOut:
    """The caller's costs on a linked trip, read-only (D-298). Every number is the host's:
    nothing is added up here, because the list may not be all of it. There is no plan and
    nothing to start a new cost from."""
    roster = expenses_svc._roster(session, trip.id)
    nm = expenses_svc.names(session, roster)

    def who(tid, n: int = 1) -> tuple[int, str]:
        # The apps tell a list's people apart by their id.
        return (tid, nm[tid]) if tid in nm else (-n, LEFT_THE_TRIP)

    def people(rows):
        return [(*who(r["person"], n), r) for n, r in enumerate(rows, 1)]
    expenses = []
    for c in sent["list"]:
        payer_id, payer = who(c["paid_by"])
        expenses.append(ExpenseOut(
            id=c["id"], trip_id=trip.id, kind=c["kind"], title=c["title"], amount=c["amount"],
            currency=c["currency"], rate=c["rate"], amount_in_trip_currency=c["converted"],
            spent_on=c["date"], payer_id=payer_id, payer_name=payer, split=c["split"],
            shares=[ExpenseShareOut(traveler_id=t, name=n, amount=s["amount"])
                    for t, n, s in people(c["shares"])], category=c["category"]))
    transfers = []
    for t in sent["transfers"]:
        (a, a_name), (b, b_name) = who(t["from"]), who(t["to"], 2)
        transfers.append(TransferOut(from_id=a, from_name=a_name, to_id=b, to_name=b_name,
                                     amount=t["amount"]))
    return ExpensesOut(
        currency=sent["currency"], total=sent["total"], expenses=expenses,
        balances=[BalanceOut(traveler_id=t, name=n, paid=b["paid"], share=b["share"],
                             net=b["net"]) for t, n, b in people(sent["balances"])],
        transfers=transfers, unlisted=sent["unlisted"],
        unconverted=[e.id for e in expenses if e.amount_in_trip_currency is None])


def _budget_out(line, actual: str = "0", nm: dict[int, str] | None = None) -> BudgetItemOut:
    b = line.item
    nm = nm or {}
    return BudgetItemOut(
        id=b.id, trip_id=b.trip_id, title=b.title, category=b.category, amount=b.amount,
        currency=b.currency, traveler_ids=line.traveler_ids,
        traveler_names=[nm.get(t, "") for t in line.traveler_ids],
        start_date=b.start_date, end_date=b.end_date,
        total=None if line.total is None else format(line.total.normalize(), "f"),
        rate=b.rate, rate_source=b.rate_source, rate_date=b.rate_date, status=b.status, place_key=b.place_key,
        activity_id=b.activity_id, notes=b.notes, sources=b.sources or [], source=b.source,
        due_on=b.due_on,
        actual=actual, owner_id=b.owner_id, proposed=getattr(line, "proposed", False),
        cancelled=getattr(line, "cancelled", False))


def plan_out(session: Session, trip: Trip, user=None, expense_rows=None) -> PlanOut:
    from decimal import ROUND_HALF_UP, Decimal
    p = expenses_svc.plan(session, trip, user)
    q = expenses_svc.quantum(p.currency or "")
    nm = expenses_svc.names(session, {*[t for ln in p.lines for t in ln.traveler_ids],
                                      *[t for t, _, _ in p.by_traveler]})
    spent: dict[str, Decimal] = {}
    for e in (expense_rows if expense_rows is not None
              else expenses_svc.visible_expenses(session, trip, user)[0]):
        if e.budget_item_id and e.kind == expenses_svc.EXPENSE and e.rate is not None:
            spent[e.budget_item_id] = spent.get(e.budget_item_id, Decimal(0)) + (
                Decimal(e.amount) * Decimal(e.rate)).quantize(q, rounding=ROUND_HALF_UP)

    def f(d):
        return format(d.normalize(), "f") if d else "0"
    return PlanOut(
        people=p.people, days=p.days, planned=f(p.planned), drafts=f(p.drafts),
        actual=f(p.actual),
        items=[_budget_out(ln, f(spent.get(ln.item.id)), nm) for ln in p.lines],
        by_category=[CategoryPlanOut(category=c, planned=f(a), drafts=f(d), actual=f(x))
                     for c, a, d, x in p.by_category],
        by_traveler=[TravelerPlanOut(traveler_id=t, name=nm.get(t, ""), planned=f(a),
                                     actual=f(x)) for t, a, x in p.by_traveler],
        unconverted=p.unconverted)


def _expense_or_404(session: Session, trip_id: str, expense_id: str, user=None):
    """The expense, if it's on this trip and the caller is on it or entered it
    (D-183); otherwise 404, exactly like a missing one."""
    from app.models import TripExpense
    e = session.get(TripExpense, expense_id)
    if (e is None or e.trip_id != trip_id
            or not expenses_svc.can_see_expense(session, user, e)):
        raise HTTPException(404, "expense not found")
    return e


def _valueerror_400(fn):
    try:
        return fn()
    except ValueError as err:
        raise HTTPException(400, str(err)) from None


@router.get("/trips/{trip_id}/expenses", response_model=ExpensesOut)
def api_expenses(trip_id: str, user=Depends(authn.current_user),
                 session: Session = Depends(get_session)):
    """The trip's costs you're on: expenses, balances and the suggested settle-up
    payments, and the planned budget (D-183)."""
    trip = scope.require_trip(session, user, trip_id)       # 404 if not visible
    return expenses_overview(session, trip, user)


@router.post("/trips/{trip_id}/expenses", response_model=ExpenseOut, status_code=201)
def api_add_expense(trip_id: str, body: ExpenseIn, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    data = expenses_svc.ExpenseInput(**body.model_dump())
    e = _valueerror_400(lambda: expenses_svc.create(session, user, trip, data))
    session.commit()
    return _one_expense_out(session, trip, e, user)


@router.patch("/trips/{trip_id}/expenses/{expense_id}", response_model=ExpenseOut)
def api_update_expense(trip_id: str, expense_id: str, body: ExpensePatch,
                       user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    e = _expense_or_404(session, trip.id, expense_id, user)
    _valueerror_400(lambda: expenses_svc.update(session, user, trip, e,
                                                body.model_dump(exclude_unset=True)))
    session.commit()
    return _one_expense_out(session, trip, e, user)


@router.delete("/trips/{trip_id}/expenses/{expense_id}", status_code=204)
def api_delete_expense(trip_id: str, expense_id: str, user=Depends(authn.current_user),
                       session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    e = _expense_or_404(session, trip.id, expense_id, user)
    expenses_svc.delete(session, e)
    session.commit()
    return None


@router.post("/trips/{trip_id}/settlements", response_model=ExpenseOut, status_code=201)
def api_record_settlement(trip_id: str, body: SettlementIn, user=Depends(authn.current_user),
                          session: Session = Depends(get_session)):
    """Record that one traveller paid another back (D-177)."""
    trip = scope.require_trip(session, user, trip_id, edit=True)
    e = _valueerror_400(lambda: expenses_svc.record_settlement(
        session, user, trip, from_id=body.from_id, to_id=body.to_id, amount=body.amount,
        currency=body.currency, spent_on=body.spent_on, rate=body.rate, notes=body.notes,
        source=body.source))
    session.commit()
    return _one_expense_out(session, trip, e, user)


@router.post("/trips/{trip_id}/rates/{code}/refresh", response_model=RateRefreshOut)
def api_refresh_rate(trip_id: str, code: str, date: str | None = None,
                     user=Depends(authn.current_user),
                     session: Session = Depends(get_session)):
    """Fetch ONE currency's rate for a day (default today) onto the trip's shared
    rate table (YONDER-237/242, D-195), then convert your costs in that currency
    that had no rate yet. Costs that already have a rate keep it. On an ended
    trip it's always today's rate (no backdating). 422 when no rate can be had."""
    from app import rates as rates_svc
    trip = scope.require_trip(session, user, trip_id, edit=True)
    cur = _valueerror_400(lambda: expenses_svc.currency_code(code))
    try:
        row = rates_svc.refresh(session, trip, user.id, cur, date)
    except ValueError as err:
        status = 400 if "not a date" in str(err) else 422
        raise HTTPException(status, str(err)) from None
    applied = expenses_svc.apply_to_unconverted(session, trip, user, cur)
    session.commit()
    return RateRefreshOut(rate=_rate_out(row), applied=applied)


def _rate_out(row) -> TripRateOut:
    return TripRateOut(currency=row.currency, quote=row.quote, rate_date=row.rate_date,
                       rate=row.rate, as_of=row.as_of, source=row.source,
                       fetched_at=row.fetched_at)


@router.put("/trips/{trip_id}/expenses/currency", response_model=ExpensesOut)
def api_set_expense_currency(trip_id: str, body: ExpenseCurrencyIn,
                             user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Change the currency balances are shown in (D-176, D-195): costs convert
    again from the trip's rate table at their own day. Rates you entered were
    against the old currency, so they are cleared and need entering again."""
    trip = scope.require_trip(session, user, trip_id, edit=True)
    _valueerror_400(lambda: expenses_svc.set_trip_currency(session, user, trip, body.currency))
    session.commit()
    return expenses_overview(session, trip, user)


@router.post("/trips/{trip_id}/expenses/{expense_id}/comments",
             response_model=ExpenseCommentOut, status_code=201)
def api_add_expense_comment(trip_id: str, expense_id: str, body: ExpenseCommentIn,
                            user=Depends(authn.current_user),
                            session: Session = Depends(get_session)):
    """Comment on an expense you're on or entered (D-185). Anyone who can see the
    expense can join the discussion, view-only shares included."""
    trip = scope.require_trip(session, user, trip_id)
    e = _expense_or_404(session, trip.id, expense_id, user)
    c = _valueerror_400(lambda: expenses_svc.add_comment(session, user, e, body.body))
    session.commit()
    return _comments_out([c], user, _user_names(session, [c.author_id]))[0]


@router.delete("/trips/{trip_id}/expenses/{expense_id}/comments/{comment_id}",
               status_code=204)
def api_delete_expense_comment(trip_id: str, expense_id: str, comment_id: str,
                               user=Depends(authn.current_user),
                               session: Session = Depends(get_session)):
    """Delete your own comment."""
    from app.models import TripExpenseComment
    trip = scope.require_trip(session, user, trip_id)
    e = _expense_or_404(session, trip.id, expense_id, user)
    c = session.get(TripExpenseComment, comment_id)
    if c is None or c.expense_id != e.id:
        raise HTTPException(404, "comment not found")
    if not expenses_svc.can_delete_comment(user, c):
        raise HTTPException(403, "you can only delete your own comments")
    session.delete(c)
    session.commit()
    return None



# --------------------------------------------------------------------------- budget (planned)
# SPEC-10 D-178–D-184: the planned side of Costs. Visible to the travellers it's
# for and whoever entered it (D-183).
def _budget_or_404(session: Session, trip_id: str, item_id: str, user=None):
    from app.models import TripBudgetItem
    b = session.get(TripBudgetItem, item_id)
    if (b is None or b.trip_id != trip_id
            or not expenses_svc.can_see_budget(session, user, b)):
        raise HTTPException(404, "planned item not found")
    return b


def _one_budget_out(session: Session, trip: Trip, b, user=None) -> BudgetItemOut:
    # Echo what was just written even if the edit took the caller off it.
    items = plan_out(session, trip, user).items
    hit = next((i for i in items if i.id == b.id), None)
    return hit or next(i for i in plan_out(session, trip, None).items if i.id == b.id)


def save_budget(session: Session, user, trip_id: str, body: BudgetBatchIn, source: str):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    items = [expenses_svc.BudgetInput(**{**i.model_dump(), "source": source})
             for i in body.items]
    out = _valueerror_400(lambda: expenses_svc.save_budget_batch(
        session, user, trip, items, replace=body.replace))
    session.commit()
    return {**out, "plan": plan_out(session, trip, user)}


@router.post("/trips/{trip_id}/budget", response_model=BudgetItemOut, status_code=201)
def api_add_budget_item(trip_id: str, body: BudgetItemIn, user=Depends(authn.current_user),
                        session: Session = Depends(get_session)):
    """Plan a cost yourself (it's kept straight away)."""
    trip = scope.require_trip(session, user, trip_id, edit=True)
    b = _valueerror_400(lambda: expenses_svc.create_budget(
        session, user, trip, expenses_svc.BudgetInput(**body.model_dump())))
    session.commit()
    return _one_budget_out(session, trip, b, user)


@router.post("/trips/{trip_id}/budget/batch")
def api_save_budget(trip_id: str, body: BudgetBatchIn, user=Depends(authn.current_user),
                    session: Session = Depends(get_session)):
    """Save budget research as drafts (see BudgetBatchIn)."""
    return save_budget(session, user, trip_id, body, source="api")


@router.patch("/trips/{trip_id}/budget/{item_id}", response_model=BudgetItemOut)
def api_update_budget_item(trip_id: str, item_id: str, body: BudgetItemPatch,
                           user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    b = _budget_or_404(session, trip.id, item_id, user)
    _valueerror_400(lambda: expenses_svc.update_budget(
        session, user, trip, b, body.model_dump(exclude_unset=True)))
    session.commit()
    return _one_budget_out(session, trip, b, user)


@router.delete("/trips/{trip_id}/budget/{item_id}", status_code=204)
def api_delete_budget_item(trip_id: str, item_id: str, user=Depends(authn.current_user),
                           session: Session = Depends(get_session)):
    trip = scope.require_trip(session, user, trip_id, edit=True)
    expenses_svc.delete_budget(session, _budget_or_404(session, trip.id, item_id, user))
    session.commit()
    return None


# ------------------------------------------------------------------ trip map (D-256)

class MapKindOut(BaseModel):
    key: str                    # flights | stays | activities | travel
    label: str
    colour: str                 # "#rrggbb", the PDF map's colour for the kind


class MapPinOut(BaseModel):
    lat: float
    lon: float
    role: str                   # from | to | via | place
    label: str = ""             # an airport code on flights, else the place's label


class MapLineOut(BaseModel):
    points: list[list[float]]   # [lat, lon] pairs, decoded; longitudes never jump 180°+
    dashed: bool = False        # a straight stand-in, not a routed road


class MapFeatureOut(BaseModel):
    id: str
    type: str
    type_label: str
    kind: str
    title: str
    subtitle: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    # D-252 (§16.2): the trip's editors only; null for a viewer. plan_status
    # firm | proposed; the proposed times are the item's pending proposal.
    plan_status: str | None = None
    proposed_starts_at: str | None = None
    proposed_ends_at: str | None = None
    colour: str
    pins: list[MapPinOut]
    line: MapLineOut | None = None


class MapUnplacedOut(BaseModel):
    id: str
    type: str
    type_label: str
    kind: str
    title: str
    subtitle: str | None = None
    starts_at: str | None = None
    ends_at: str | None = None
    # D-252 (§16.2): the trip's editors only; null for a viewer. plan_status
    # firm | proposed; the proposed times are the item's pending proposal.
    plan_status: str | None = None
    proposed_starts_at: str | None = None
    proposed_ends_at: str | None = None
    no_date: bool               # Unscheduled (D-210); drawn too if it has a pin
    no_pin: bool                # nothing to put on the map


class TripMapOut(BaseModel):
    trip_id: str
    kinds: list[MapKindOut]
    hidden: list[str]           # the caller's own choice, the same on every trip
    features: list[MapFeatureOut]
    unplaced: list[MapUnplacedOut]
    # D-252: true for the trip's editors, who get proposals as a layer the
    # "proposals" entry in `hidden` switches off (it's not a kind).
    proposals: bool = False


class MapFiltersIn(BaseModel):
    hidden: list[str] = []


class MapFiltersOut(BaseModel):
    hidden: list[str]


@router.get("/trips/{trip_id}/map", response_model=TripMapOut)
def api_trip_map(trip_id: str, user=Depends(authn.current_user),
                 session: Session = Depends(get_session)):
    """The trip's timeline as map data (SPEC-8 §17, D-256): flights as arcs,
    travel as lines, places as pins, from the pins already stored (nothing is
    looked up). `unplaced` is the side panel: items with no date or no pin.
    `hidden` is the caller's saved filter; the app hides those kinds itself.
    Anyone who can view the trip may read it, a view-only share included."""
    from app.trips import trip_map
    trip = scope.require_trip(session, user, trip_id)       # 404 if not visible
    return trip_map.trip_map(session, trip, user)


@router.put("/me/trip-map-filters", response_model=MapFiltersOut)
def api_put_trip_map_filters(body: MapFiltersIn, user=Depends(authn.current_user),
                             session: Session = Depends(get_session)):
    """Save which trip-map kinds you turned off (D-256): the same on every trip,
    device and app. Send the whole list; [] shows everything. `proposals`
    switches off an editor's proposals layer (D-252)."""
    from app.trips import trip_map
    unknown = sorted(set(body.hidden) - trip_map.HIDE_KEYS)
    if unknown:
        raise HTTPException(status_code=422,
                            detail=f"hidden: unknown kind {', '.join(unknown)}; "
                                   f"use {', '.join(k for k, _, _ in trip_map.KINDS)} "
                                   f"or {trip_map.PROPOSALS}")
    me = session.get(User, user.id)
    me.trip_map_hidden = trip_map.clean_hidden(body.hidden) or None
    session.commit()
    return MapFiltersOut(hidden=trip_map.clean_hidden(me.trip_map_hidden))
