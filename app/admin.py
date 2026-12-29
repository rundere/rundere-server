"""SQLAdmin over the models (D-18: the raw table explorer; ~30 lines of
config). Reached only via the internal Traefik router in production. The
RuleSetting view is the D-25 per-rule management UI."""
import rules as rules_module
import wtforms
from sqladmin import Admin, ModelView

from app import models, scope
from planning import catalog as _catalog
from discover.resolvers.language import PHRASE_KEYS as _PHRASE_KEYS


class LinesField(wtforms.TextAreaField):
    """A JSON list edited as one value per line.

    The column stores a list, but asking someone to hand-write
    ["A","B"] in a text box is a needless trap — an unbalanced quote silently
    becomes a validation error about a type they never chose to care about."""

    def _value(self):
        if self.raw_data:
            return self.raw_data[0]
        return "\n".join(self.data or [])

    def process_formdata(self, valuelist):
        raw = valuelist[0] if valuelist else ""
        self.data = [line.strip() for line in raw.splitlines() if line.strip()]


def _theme(admin) -> None:
    """Give the admin the review queue's visual identity (D-30).

    Rather than forking SQLAdmin's templates, register the packaged ones under
    a "_sqladmin" prefix so our override can `extend` the original and add a
    stylesheet in its head_tail block. Nothing breaks when SQLAdmin updates.
    """
    from pathlib import Path

    from jinja2 import ChoiceLoader, FileSystemLoader, PackageLoader, PrefixLoader

    overrides = Path(__file__).parent / "review" / "admin_templates"
    shared = Path(__file__).parent / "review" / "templates"
    env = admin.templates.env
    from app.icons import icon, review_badge
    env.globals["icon"] = icon           # the shared header uses it
    env.globals["review_badge"] = review_badge
    from app.assets import asset
    env.globals["asset"] = asset
    env.loader = ChoiceLoader([
        FileSystemLoader(str(overrides)),
        PrefixLoader({"_sqladmin": PackageLoader("sqladmin", "templates")}),
        # Last, and only reached for names the two above don't define — so the
        # admin can {% include %} the shared global header (_appheader.html)
        # without any base.html/layout.html name clashing with SQLAdmin's own.
        FileSystemLoader(str(shared)),
        env.loader,
    ])


def _registry_field(row, field: str):
    """rule_settings rows carry only rule_id + mode; everything human-readable
    comes from the rules.py registry at render time. A row with no registry
    entry (renamed/removed rule) shows a warning rather than a blank cell."""
    rule = rules_module.RULES.get(getattr(row, "rule_id", None))
    if rule is None:
        return "— no registry entry (renamed or removed rule?)"
    if field == "critical":
        return "YES — encodes a past real-world failure" if rule.critical else ""
    return getattr(rule, field, "")


def mount_admin(app, engine) -> None:
    admin = Admin(app, engine, title="Run·dere")
    _theme(admin)

    # 4.0 Phase 2 (D-124): the admin UI surfaces ONLY platform administration and
    # the traveller roster (for linking a user to a traveller). NO personal travel
    # data — captures (TravelItem), ingest batches, commit attempts, item keys,
    # artifacts, trips, or trip activities — is exposed here. Those remain in the
    # database only. Travel is deeply personal; an admin administers the platform,
    # they do not browse anyone's trips (owner privacy directive, 2026-08-28).

    class SourceRuleAdmin(ModelView, model=models.SourceRule):
        column_list = [models.SourceRule.name, models.SourceRule.enabled,
                       models.SourceRule.position]

    class ApiKeyAdmin(ModelView, model=models.ApiKey):
        column_list = [models.ApiKey.client_name, models.ApiKey.created_at,
                       models.ApiKey.revoked_at, models.ApiKey.last_used_at]
        column_details_exclude_list = [models.ApiKey.key_hash]
        # Editing is for naming and revoking; the hash and owner are never a form
        # field (YONDER-293).
        form_columns = [models.ApiKey.client_name, models.ApiKey.revoked_at]
        can_create = False          # creation happens via CLI so the plaintext
                                    # is shown exactly once

    class RuleSettingAdmin(ModelView, model=models.RuleSetting):
        name = "Rule Setting"
        name_plural = "Rule Settings"
        # The table stores only rule_id + mode; the human-readable text lives
        # in the rules.py registry (D-25: rules are code, enablement is data).
        # Join them here so the screen is usable without cross-referencing
        # RULES.md — a bare list of rule IDs tells the operator nothing.
        column_list = ["rule_id", "group", "summary", "critical",
                       models.RuleSetting.mode, models.RuleSetting.note,
                       models.RuleSetting.updated_at]
        column_labels = {"rule_id": "Rule", "group": "Group",
                         "summary": "What it checks", "critical": "Critical",
                         "mode": "Mode", "note": "Note",
                         "updated_at": "Updated"}
        column_details_list = column_list
        column_searchable_list = [models.RuleSetting.rule_id,
                                  models.RuleSetting.mode]
        column_sortable_list = [models.RuleSetting.rule_id,
                                models.RuleSetting.mode]
        column_default_sort = "rule_id"
        page_size = 100                     # all 57 rules on one screen
        can_create = can_delete = False     # rows come from the registry (D-25)

        column_formatters = {
            "group": lambda m, _: _registry_field(m, "group"),
            "summary": lambda m, _: _registry_field(m, "summary"),
            "critical": lambda m, _: _registry_field(m, "critical"),
        }
        column_formatters_detail = column_formatters

    class TravelerIdentityAdmin(ModelView, model=models.TravelerIdentity):
        name = "Traveller"
        name_plural = "Travellers"
        # D-124: the admin roster is a LINKING tool only — name + kind. Personal
        # traveller attributes a user entered (nationality, aliases, notes,
        # AirTrail mapping) are NOT shown here; each user edits their own at
        # Travel profile (/trips/settings/travel-profile). D-35: exactly one row
        # is kind="self".
        # `generic` (D-100) is a roster flag, not a personal attribute. D-249:
        # this is where an admin promotes a trip's quick-added placeholder guest
        # to a real traveller, who then shows up in the Users picker.
        column_list = [models.TravelerIdentity.display_name,
                       models.TravelerIdentity.kind,
                       models.TravelerIdentity.generic]
        # SQLAdmin's details page shows EVERY column unless told otherwise, which
        # put nationality, aliases and notes in front of an admin, opted-out
        # users' included (YONDER-293). Same two fields as the list.
        column_details_list = column_list
        column_labels = {"display_name": "Name", "kind": "Kind",
                         "generic": "Placeholder guest"}

        form_columns = ["display_name", "kind", "generic"]
        # `kind` is a closed vocabulary (self | guest, D-35) — force the choice.
        form_overrides = {"kind": wtforms.SelectField}
        form_args = {
            "kind": {"choices": [("self", "self — the deployment owner"),
                                 ("guest", "guest")],
                     "default": "guest",
                     # D-150/D-186: AirTrail is per person now, so 'self' only
                     # marks whose captures an ownerless capture belongs to.
                     "description": "Exactly one traveller is 'self': the deployment "
                     "owner. Everyone else is a guest. AirTrail and AdventureLog "
                     "are connected per person under Settings → Connections."},
            "generic": {"description": "A headcount stand-in added from a trip. "
                        "Discovery and packing skip it, and it can't be linked to "
                        "an account. Untick it to make this a real traveller."},
        }

        # Someone in a household is its managers' alone (SPEC-16 §4), and a name on a
        # linked trip its joiner's (SPEC-14 §6.1): not listed, and by id as missing as a
        # wrong one, for the list, search, details, edit, rename and delete alike.
        def list_query(self, request):
            return super().list_query(request).where(
                scope.own_people(), models.TravelerIdentity.household_id.is_(None))

        def count_query(self, request):
            return super().count_query(request).where(
                scope.own_people(), models.TravelerIdentity.household_id.is_(None))

        def _stmt_by_identifier(self, identifier):
            return super()._stmt_by_identifier(identifier).where(
                scope.own_people(), models.TravelerIdentity.household_id.is_(None))

        # Both write, so they run in a worker thread, as form routes do (app/forms.py).
        async def on_model_delete(self, model, request):
            from starlette.concurrency import run_in_threadpool

            from app.db import SessionLocal
            from app.trips import who
            going = model.id

            def work():
                with SessionLocal() as s:               # SQLite gives the id out again
                    who.stop_waiting(s, going)
                    s.commit()
            await run_in_threadpool(work)

        async def after_model_delete(self, model, request):
            # Their homes and profiles too, or the next traveller made would get
            # them, with no mark left to say whose they are (D-294). And the credit for
            # what they changed from another server (SPEC-14 §9).
            from starlette.concurrency import run_in_threadpool

            from app import link_edits
            from app.db import SessionLocal
            gone = model.id

            def work():
                with SessionLocal() as s:
                    for M in (models.HomeProfile, models.PackingProfile,
                              models.DiscoveryProfile):
                        s.query(M).filter(M.traveler_id == gone).delete(
                            synchronize_session=False)
                    link_edits.uncredit(s, gone)
                    s.commit()
            await run_in_threadpool(work)

        async def on_model_change(self, data, model, is_created, request):
            if model is None:                           # brought into a household just now
                raise ValueError("That traveller can't be changed here.")
            # A placeholder is skipped everywhere (D-100): someone with a login
            # would vanish from their trips' preferences unasked (D-289).
            if data.get("generic") and not model.generic and not is_created:
                from starlette.concurrency import run_in_threadpool

                from app.db import SessionLocal
                from app.trips import who
                changing = model.id

                def has_login():
                    with SessionLocal() as s:
                        return bool(who.with_login(s, [changing]))
                if await run_in_threadpool(has_login):
                    raise ValueError(f"{model.display_name} has a login, so they can't be "
                                     "a placeholder guest. Unlink their account first.")
            # D-265: a traveller belongs to whoever makes them, here the admin.
            if is_created and not model.owner_id:
                from app import scope
                model.owner_id = getattr(scope.user_of(request), "id", None)

    class PackingCatalogItemAdmin(ModelView, model=models.PackingCatalogItem):
        name = "Packing Item"
        name_plural = "Packing Items"
        # The owner-editable packing item catalog (D-84): seeded from
        # planning/data/items.json, then managed HERE instead of by editing JSON.
        # archetypes.json references these ids, so retire an item with `enabled`
        # rather than deleting it out from under a template reference.
        column_list = [models.PackingCatalogItem.id, models.PackingCatalogItem.label,
                       models.PackingCatalogItem.category, models.PackingCatalogItem.bag,
                       models.PackingCatalogItem.weight_g,
                       models.PackingCatalogItem.volume_l,
                       models.PackingCatalogItem.enabled,
                       models.PackingCatalogItem.tags]
        column_labels = {"id": "Item id", "weight_g": "Weight (g)",
                         "volume_l": "Size (L)"}
        column_searchable_list = [models.PackingCatalogItem.id,
                                  models.PackingCatalogItem.label,
                                  models.PackingCatalogItem.category]
        column_sortable_list = [models.PackingCatalogItem.category,
                                models.PackingCatalogItem.label]
        column_default_sort = "category"
        page_size = 200
        # Edit the human fields. `id` is auto-derived from the label on create
        # (its slug, e.g. "Car Phone Mount" -> car_phone_mount) — SQLAdmin drops
        # the PK from the create form, so listing it here would just insert NULL.
        # `variants`/`updated_at` stay off the form. The seed fields (5.0,
        # SPEC-5 §6.3) say which questionnaire answers put it in a new inventory.
        form_columns = ["label", "category", "bag", "weight_g", "volume_l", "tags", "seed",
                        "styles", "seed_qty", "minimal", "enabled"]
        form_overrides = {"tags": LinesField, "seed": LinesField, "styles": LinesField,
                          "category": wtforms.SelectField, "bag": wtforms.SelectField}
        form_args = {
            "tags": {"description": "One tag per line (e.g. modest, warm, formal)."},
            # D-232: blank = the shipped estimate, else the category default.
            "volume_l": {"description": "Rough packed size of one, in litres, for the "
                                        "bag fit. Blank: the shipped estimate."},
            "seed": {"description": "Questionnaire answers that seed it, one per line "
                                    "(e.g. basics, care:hair, tech:camera). "
                                    "Empty: never seeded, only suggested."},
            "styles": {"description": "masc, fem or neutral, one per line. "
                                      "Empty: every style."},
            "seed_qty": {"description": "How many a new inventory starts with (1 if empty)."},
            "minimal": {"description": "Footwear: kept for people who pack minimal footwear."},
            # From the catalogue itself, so a new category ("gear", 5.0) shows.
            "category": {"choices": [(c, c) for c in _catalog.categories()]},
            # Single-select on purpose: anything that fits carry-on also fits
            # checked, so carry-on is the safe default for a new item.
            "bag": {"choices": [("carry_on", "carry-on"), ("checked", "checked")],
                    "default": "carry_on"},
        }

    # NB: Bag has NO SQLAdmin view since 5.0 (SPEC-5 §6.6): bags belong to
    # people and are edited on their Inventory page (Packing profile →
    # Inventory). Pre-5.0 ownerless bags show on an admin's own Inventory page
    # (scope.own_filter), so nothing is stranded.
    # NB: PackingProfile has NO SQLAdmin view on purpose — it's edited through the
    # structured form at /trips/settings/packing-profile (Administer → Packing
    # profile), not a raw-JSON table (D-86).

    class PhrasebookPhraseAdmin(ModelView, model=models.PhrasebookPhrase):
        name = "Phrasebook Phrase"
        name_plural = "Phrasebook"
        # The editable traveller phrasebook (3.6): seeded from phrases.json, then
        # managed here. One row per (language, phrase key). `source` marks vetted
        # vs generated — flip a generated row to `vetted` to PROMOTE an
        # LLM-generated phrasebook into the trusted set. `id` auto-derives from
        # lang_code:phrase_key on create (SQLAdmin drops the PK from the form).
        column_list = [models.PhrasebookPhrase.lang_code,
                       models.PhrasebookPhrase.phrase_key,
                       models.PhrasebookPhrase.text,
                       models.PhrasebookPhrase.pronunciation,
                       models.PhrasebookPhrase.source,
                       models.PhrasebookPhrase.enabled,
                       models.PhrasebookPhrase.updated_at]
        column_labels = {"lang_code": "Language", "phrase_key": "Phrase",
                         "pronunciation": "Pronunciation"}
        column_searchable_list = [models.PhrasebookPhrase.lang_code,
                                  models.PhrasebookPhrase.phrase_key,
                                  models.PhrasebookPhrase.source]
        column_sortable_list = [models.PhrasebookPhrase.lang_code,
                                models.PhrasebookPhrase.phrase_key,
                                models.PhrasebookPhrase.source]
        column_default_sort = "lang_code"
        page_size = 200
        form_columns = ["lang_code", "phrase_key", "text", "pronunciation",
                        "source", "enabled"]
        form_overrides = {"phrase_key": wtforms.SelectField,
                          "source": wtforms.SelectField}
        form_args = {
            "lang_code": {"description": "ISO language code, e.g. hi, kn, de."},
            "phrase_key": {"choices": [(k, f"{k} — {lbl}")
                                       for k, lbl in _PHRASE_KEYS]},
            "text": {"description": "The phrase in the language's own script."},
            "pronunciation": {"description": "Simple romanised pronunciation."},
            "source": {"choices": [("vetted", "vetted — trusted"),
                                   ("generated", "generated — from the LLM, review")],
                       "default": "vetted",
                       "description": "Flip generated → vetted to promote it."},
        }

    class RegionalLanguageAdmin(ModelView, model=models.RegionalLanguage):
        name = "Regional Language"
        name_plural = "Regional Languages"
        # The editable region→language map (3.6): seeded from
        # regional_languages.json. One row per (country, region, language) — the
        # regional resolver surfaces these for a city in that region, beyond the
        # national official set. Region is matched case-insensitively.
        column_list = [models.RegionalLanguage.country,
                       models.RegionalLanguage.region,
                       models.RegionalLanguage.lang_code,
                       models.RegionalLanguage.enabled,
                       models.RegionalLanguage.updated_at]
        column_labels = {"country": "Country (ISO-2)", "region": "Region/state",
                         "lang_code": "Language"}
        column_searchable_list = [models.RegionalLanguage.country,
                                  models.RegionalLanguage.region,
                                  models.RegionalLanguage.lang_code]
        column_sortable_list = [models.RegionalLanguage.country,
                                models.RegionalLanguage.region]
        column_default_sort = "country"
        page_size = 200
        form_columns = ["country", "region", "lang_code", "enabled"]
        form_args = {
            "country": {"description": "ISO-2 country code, e.g. IN, ES, CA."},
            "region": {"description": "State/province name as geocoded, "
                       "e.g. Karnataka (matched case-insensitively)."},
            "lang_code": {"description": "ISO language code, e.g. kn, ca, fr."},
        }

    # Platform administration + the traveller roster only (D-124). ApiKey stays
    # (revoking a compromised ingest key is platform admin, and keys are minted
    # by CLI); it never shows the key itself, only client name + status.
    for view in (SourceRuleAdmin, ApiKeyAdmin, TravelerIdentityAdmin,
                 RuleSettingAdmin,
                 PackingCatalogItemAdmin, PhrasebookPhraseAdmin,
                 RegionalLanguageAdmin):
        admin.add_view(view)
