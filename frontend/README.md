# JobSift operator API gateway (no web screens)

The old pages, visual components, and styles are removed. This directory stays
named `frontend` so the existing deployment root does not move. It now contains
only the protected Next.js route handlers and their server-side helpers and tests.
Legacy screens return 404; there is no public dashboard or login page.

Job discovery, matching, scheduled inventory collection, and Sheet delivery stay
in the Python package and existing workflows. The separate JobSift read service
implements `GET /api/v1/clients/{client_id}/jobs` and job detail endpoints.
Use scoped read-only credentials for an eventual application dashboard. Do not
reuse the owner credential, copy client IDs into public settings, or expose
dispatch, provisioning, or Sheet controls to a bidding dashboard.

The existing private control endpoints for status, dispatch, batch review, Sheet
registration and onboarding keep their current permissions and request rules.
An owner can request a server session by POSTing form-encoded `access_key` to
`/api/owner/session` on the validated same origin. Success returns JSON and the
existing signed HttpOnly cookie; it no longer redirects to a page. Production
requires Vercel deployment protection and the original owner configuration.
No credentials or active configuration are changed by this draft.

Before release, confirm both the replacement route for any manual operator duties
you still need and access to the read service for the approved profile. Use the
existing signed owner API and exact release checks; do not enable new writes,
start a workflow, or alter schedules just to rehearse this change.

```sh
npm ci
npm run lint
npm run build
npm test
```

CI separately checks authenticated and unauthenticated access with throwaway
credentials. It runs no production workflow to validate the gateway.
