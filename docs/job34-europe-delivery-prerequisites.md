# JOB-34: paired US and Europe delivery

The paired duplicate guard applies only to registered Sheet delivery for `nicocipher`
and `europe_software_remote_v1`. Keep quotas, matching, destinations, and approval
separate. Delivery records and imported or observed history prevent a second
placement in the paired Sheet. A peer journal overlapping selected vacancy identity
must reconcile before another append. A timed-out append is not proof of no write.
Paired clients cannot make new legacy/raw Sheet sends. The normal runner needs a
registered Sheet and an active delivery profile. Verify the exact existing US
profile, destination mapping and plan binding before a later activation; this
disposable replay does not verify current production credentials or registration.

The Europe profile remains unprovisioned in production. For a later separately
approved release, confirm the real Europe-owned destination ID, worksheet ID,
columns, writer identity, country coverage and role brief with the operator.
Use the existing profile controls to register that exact destination and verified
scope paused/review-only. Never use the fake test mapping outside a disposable
database. Confirm the separate SearchBrief enforces explicit Europe eligibility,
fully remote work, dates verified within 72 hours, and a batch cap of two per
employer. Do not reuse a Gemini destination or copy US delivery configuration.
Do not schedule or publish until the operator independently authorizes it and the
existing runtime budget, binding and delivery prerequisites are satisfied.

The earlier Antigravity commits were not available in this checkout or upstream.
The disposable replay uses exact current main plus this patch and requires no
external Sheets API or paid service. PostgreSQL uses the existing shared advisory
lock; no schema or storage changes are needed.

Historical legacy Sheet deliveries and destination observations remain duplicate
proof, and a legacy unresolved append holds the overlapping registered delivery.
Reconcile that old receipt before any later approved activation; do not re-send it.

## Later paused registration (not authorized by this patch)

The existing `Configure Client Delivery Profile` workflow has an explicit
`registration_scope=paired_europe` branch. It is not normal onboarding, and nothing
is selected from a client display name. The standard path remains the default
and does not accept the reserved Europe ID.

For a future separately approved run, supply a private
`JOBSIFT_EUROPE_SHEET_REGISTRATION_JSON` secret (do not replace the existing
standard registration secret). Its existing registration schema requires
`client_id=europe_software_remote_v1`, a distinct stable destination ID, display
name, the confirmed workbook and existing worksheet, and exact column mapping.
Preflight uses no service credentials. The paired workflow uses read-only Sheet
inspection: it does not create tabs, seed headers, append, or reconcile.

Dispatch inputs must explicitly name a reviewed plan under
`config/sourcing_plans/`, plus the approved daily quota and IANA timezone, with
`status=paused` and `delivery_mode=review`. The plan ID and its SearchBrief client
ID must both be `europe_software_remote_v1`. The brief must list an explicit
nonempty subset of the existing supported Europe country definitions using
canonical names or ISO codes (for example, `United Kingdom`, ISO `GB`, or existing alias `UK`;
`Germany` or `DE`; `Poland` or `PL`). Never infer a country set from `Europe` or
`EMEA`. It must require fully remote roles, reject unknown country,
work-mode and age evidence, enforce freshness of at most 72 hours, and cap at
two jobs per employer per batch. No proposed plan, country set, or worksheet
is supplied here. Keep the user-confirmed plan separate from the US brief.
A plan target is required by the existing schema; reuse approved registry
targets rather than adding coverage. The profile runner reads existing shared
inventory; do not use this plan to start a new crawl.

The serialized job reads and validates the plan and profile inputs before
running the existing `destination register-google-sheet-file --existing-only`
and `delivery-profile set-from-registration` commands. It intentionally omits
`--reconcile` on the paused path. Do not run production toggles, or bypass the
shared lock by invoking remote profile mutations from a shell.

## Headcount Labs separation

Paused registration does not authorize discovery. The normal discovery caller
does not load a Europe SearchBrief from either profile store. Although the
Headcount Labs class accepts an explicit Europe brief, its existing absent-brief
behavior can still perform generic discovery-only queries over its built-in
fallback countries. Do not use that fallback as the paired profile scope, or
treat a paused profile as approval to widen sourcing. A separately authorized
future integration should require a confirmed exact active profile/binding and
use only its reviewed explicit countries; an empty/invalid brief must not fall
back to a region for that profile.
