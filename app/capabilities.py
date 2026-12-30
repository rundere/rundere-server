"""What this server can do, for apps to ask before they offer it (D-244).

`GET /api/v1/auth/methods` returns `capabilities`: a list of short, stable,
lowercase names. An app gates a feature on a name instead of guessing from a
404 or from the version number, so a build keeps working across server releases.

Rules for the list:
- A name is added when a feature ships and is never renamed or reused. The
  list only grows (an app may have been built against any earlier name).
- A name is present only when the feature works *on this server*: data export
  and account deletion need sign-in on and aren't on a demo server, so they are
  absent there even though the code exists.
- Unknown names are ignored by apps. Adding one is never a breaking change.
"""
from __future__ import annotations

from app.config import settings


def current() -> list[str]:
    from app import account_deletion, demo, linked_trips, trip_links
    names = [
        "trip_pdf_flags",      # timeline.pdf honours times, addresses, maps, details (D-233)
        "release_notes",       # GET /release-notes and /release-notes/seen (D-234)
        "places_suggest",      # GET /places/suggest (SPEC-11)
        "places_lists",        # /places/lists (SPEC-11)
        "themes",              # GET /themes, ui_theme and scenery on /auth/me (D-237..D-240)
        "theme_scene_png",     # each theme's scene also published as PNG (D-245)
        "trip_create",         # POST /trips: the caller owns it and is on its roster (5.0.3)
        "trip_roster",         # GET/POST/DELETE /trips/{id}/travelers (5.0.3)
        "trip_preferences",    # trip_preferences on GET /trips/{id}: the roster's combined constraints (D-251)
        "trip_map",            # GET /trips/{id}/map, PUT /me/trip-map-filters (D-256)
        "theme_surprise",      # ui_theme "random" + theme_every on PATCH /auth/me (D-257)
        "theme_next_trip",     # ui_theme "next-trip", theme_fallback; trips' theme (D-259)
        "trip_packing_controls",  # PUT /trips/{id}/packing/bags and /templates (YONDER-411)
        "discover_controls",   # edit, lock and re-run your findings; hide your Discover rows (YONDER-411)
        "trip_manage",         # DELETE /trips/{id}, /trips/{id}/shares, PUT /trips/{id}/owner (YONDER-409)
        "my_profiles",         # edit your own discovery and packing profiles: /me/discovery-profile, /me/packing-profile (YONDER-408)
        "my_inventory",        # your inventory, bags and packing templates: /me/inventory, /me/bags, /me/packing-templates (YONDER-408)
        "timeline_proposals",  # proposed vs firm times: ActivityOut plan fields, …/proposal, lock, unlock, day_start_time (D-252, D-253)
        "day_view",            # same_day on PUT …/proposal: a day's hour grid never changes the day (D-261)
        "booking_costs",       # review items carry a booking's price (`costs`, fields group "costs"); logging adds its Costs (D-263)
        "review_state",        # review items carry `state` (ignored included); GET /review?trip= (YONDER-426)
        "review_can_edit",     # review items carry `can_edit`; view-only ones offer no action or editable field (YONDER-427)
        "traveller_marks",     # every list of people carries kind + has_account, ordered you, your household in a picker, logins, guests (YONDER-428)
        "discover_languages",  # GET /discover/languages: what a language finding can be edited to (YONDER-429)
        "traveller_scope",     # every list of people offers only your own people; travellers have owners (D-265)
        "cancellation",        # cancelled items and trips: `cancelled`/`cancel_reason` on ActivityOut, TripSummary and their PATCH; ?include_cancelled=true on the trip snapshot (D-268, D-269)
        "share_requests",      # `choices` holds only people you know; /trips/{id}/share-requests asks anyone else, /share-requests answers (D-285)
        "household_people",    # /me/household/people, and `?for=` on /me/discovery-profile and /me/packing-profile: people without a login (SPEC-16)
        "households",          # /me/household: who is in it, invitations, sharing new trips; via_household on a trip's shares, household on its choices (SPEC-16)
        "my_trip_preferences",  # GET/PUT /trips/{id}/my-preferences: the caller's own yes or no; trip_preferences carries `not_included` (D-289)
        "admin_own_lists",     # an admin's lists are their own; GET /trips?support=true adds support-access trips (D-267)
    ]
    if account_deletion.available():
        names.append("account_delete")     # the web Delete page exists (D-242)
    if bool(settings.auth_required) and not demo.enabled():
        names.append("data_export")        # the web Export page exists (D-241)
        names.append("household_accounts")  # /me/household/accounts, GET /trips?managed=true, managed_account on TripSummary, managers on /trips/{id}/shares (SPEC-16 §4.1)
    if trip_links.hosting():
        names.append("trip_invites")       # /trips/{id}/links: invite people on other servers (SPEC-14 §8)
    if linked_trips.joining():
        names.append("linked_trips")       # people here join trips on other servers; hosted_on, refreshed_at and can_edit_items on TripSummary (SPEC-14 §8, §9)
    return names
