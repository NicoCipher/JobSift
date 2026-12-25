# Prospective one-shot JobSift hosted Sentry proof (branch only)

This is **not a production CI replacement**, deployment, live source check or
feature release. Reuse the already registered `.github/workflows/ci.yml` only
on the temporary `cipher/jobsift-sentry-hosted-once-dec25` branch. Never merge
this branch's workflow over main. Existing production workflows, frontend UI behavior,
settings, database, Sheets and scheduled execution stay unchanged.

The exact reviewed backend SDK is `sentry-sdk==3.1.0`, with one daemon transport
slot, no retries, no queue, and a bounded CLI-exit join. The proof injects a
fixed synthetic `AssertionError` at the actual `source_discovery.main` entry
before any business operation. It invokes the same existing module guard and
reporter, not an alternative sender. The parent accepts only the expected child
exit and fixed ingest marker; it never echoes child stdout or stderr. The
process retains no provider/Neon/Sheet credentials, repository token, proxy or
ambient user configuration. The known Python SDK egress path allows exactly
one guarded POST, one DNS lookup and one connection to the independently pinned
EU project, certificate verification required, no redirects/retries or raw
data. A final allowlist verifies the actual serialized envelope. This Python
fence is not a kernel firewall against hostile native code. No cache, artifact,
DB write or deployment object is created by the test.

## External prerequisites — not performed by this change

1. Verify the exact latest main, its backend donor equivalence and a clean
   branch candidate. Independently verify the GitHub project is eligible for
   the free standard hosted runner. **Before any branch publication**, confirm
   the exact branch is excluded from Vercel/other previews. If that requires a
   frontend `vercel.json` change, this candidate now carries the separately
   approved exact test-branch preview exclusion while preserving the existing
   owner-auth branch exclusion. Independently verify the effective Vercel project
   root and rule before publication; never publish without that fence or a
   confirmed external equivalent. Branch publication is separate
   from actual dispatch and requires authorization.
2. Separately approve a dedicated GitHub environment
   `jobsift-sentry-hosted-once-dec25`, restricted to the exact temporary branch,
   with a built-in required reviewer and no bypass; protected branch-only
   secrets, no inherited production secrets. Verify the selected GitHub plan
   supports these requirements; if it does not, hold rather than remove them.
   `deployment: false` avoids a deployment object and is incompatible with
   custom protection rules; use built-in protections only.
3. Dispatch exactly one separately authorized manual run on the branch. Verify
   exact run ID, run attempt 1, commit SHA, repository, workflow and protected
   pending job. The preflight job has no secrets. While protected job is waiting,
   separately configure **environment-only** temporary secrets, never repository
   secrets, input values, committed data, logs or output:
   - `JS_SENTRY_TEST_RUN_ID_DEC25`: exact approved run ID.
   - `JS_SENTRY_TEST_SHA_DEC25`: exact approved test branch commit SHA.
   - `JS_SENTRY_TEST_PROJECT_ID_DEC25`: independently verified numeric ID of the
     intended **jobsift-server** EU project, not DepotFlow.
   - `JS_SENTRY_TEST_DSN_SHA256_DEC25`: independently computed lowercase SHA-256
     of the exact approved DSN, retained separately before secret injection.
   - `JS_SENTRY_TEST_DSN_DEC25`: the exact approved EU project DSN, obtained
     securely and never printed.
   Verify the unique secret names are not inherited at a wider scope. The first
   protected step checks exact run/commit/project/digest **without** DSN. Only
   after public dependency and fake tests pass does the last step get the DSN.
   No real network effect is authorized simply by this code or by preflight.
4. Only approve the exact pending protected job, once. A second dispatch cannot
   match the first external run pin; a rerun cannot match attempt 1. The one-shot
   request fence is consumed even on malformed envelope or transport failure.
   No retry on rejection, timeout or ambiguous result. `synthetic_ingest_accepted`
   means HTTP 2xx at the exact ingest project; it is **not** confirmed dashboard
   visibility. Verify one expected fixed-category event privately in the intended
   project. If unconfirmed, investigate without repeating the send.
5. After terminal result, separately authorize cleanup of only the temporary
   secrets, environment and branch. Do not alter production settings, scheduling,
   account or unrelated keys. No branch deletion or cleanup is done here.

Official references: [manual workflows](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch),
[protected environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments),
[environment deployment behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#jobsjob_idenvironment),
[GitHub secrets](https://docs.github.com/en/actions/reference/security/secrets),
[SDK custom transports](https://docs.sentry.io/platforms/python/configuration/options/#transport).
