# Cypher US: up to three jobs per employer per batch

This adds a separate version-four file plan and brief, not an activation.
Compared to the known version-two brief, the only policy difference is the
maximum of three distinct vacancies per employer per batch. Ranking still
gives each employer a first slot before allocating second and third slots.
Freshness, full-remote eligibility, duplicate grouping, quota, cooldown and
delivery journal remain unchanged. Gemini and scheduling are outside scope.

Before release, read back the exact current authority for the private Cypher
US destination. If it uses the file plan, adopt version four by the authorized
profile change; if it uses a managed brief, revise that exact brief and
verify new revision/hash provenance using the existing guard pathway. Do not
change other profiles or bypass an active binding. A merge of this candidate
does not change a stored production profile. Preserve in-flight batches and
do not republish them with new rules. Verify on a subsequent allowed inventory
scope, without a separately launched full refresh, that four distinct jobs
from a single employer cannot produce a fourth delivery in one batch.

## Dec 17 saved-evidence review — remain inactive

Dependency: #240's explicit PostgreSQL upgrade and vacancy admission/release
guard. The three-slot path fails closed on an older application installation.
A board/employer without sufficient exact official history remains at cap
one, and an ambiguous delivered alias is held. Neither this draft nor a
merge by itself activates the US v4 brief. Europe and existing briefs remain
unchanged; the four separately held links are outside this replay.

For saved inventory run #187 (50067962820), the reported old-cap result was
five delivered and eight held. The saved refresh plan, result, and one
normalized Greenhouse shard do not contain the complete frozen 13-candidate
batch, ordered dispositions, exact original-publication proof, delivered
identity state or employer distribution. They cannot establish an exact
incremental delivery gain. At most eight additional candidates could come
from those eight held; zero is possible under the stronger identity check.
Do not treat the upper bound as a delivery prediction.

The #240 disposable upgrade rehearsal exercised the actual candidate assembly
and finalize/retry using four independently identified synthetic fresh jobs
on a clean board: three selected and appended once to a disposable CSV;
fourth held. This is a test, not production yield.
