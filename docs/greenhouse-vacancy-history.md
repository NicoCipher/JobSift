# Greenhouse vacancy history (draft)

A posting ID identifies one public link, not necessarily one vacancy. Group
links only when an exact official Greenhouse board supplies both the same
internal job ID and the same requisition ID. Missing or conflicting IDs do
not merge. Older evidence waits in a compact vacancy-key/date table, not a
second copy of descriptions.

Record the earliest timezone-aware first-published date observed for each
verified vacancy. Never refresh it from an edit or a newer link. At both
batch preparation and before writing to the destination, an earlier known
date can prevent eligibility; it cannot make an undated source fresh. The
history can remain after inventory retention removes an old posting.

The change adds a database table and does not reconstruct identities for
postings stored before this version. Before deployment, reconcile only
authorized saved records with both verified keys and original publication
evidence. Do not treat missing historical data as proof that a repost is new.
Verify the database schema and historical coverage before increasing the
per-company cap. Scope the release separately; no scheduling, Gemini or
destination changes are part of this patch.
