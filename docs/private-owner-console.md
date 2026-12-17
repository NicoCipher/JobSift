# JobSift private owner console

The first draft adds a clean, protected owner overview for Clients and Runs.
It reads existing operator snapshots and GitHub step metadata on demand. It
neither triggers a workflow nor opens a database connection. The old entry
points are untouched until an approved cutover. The application/bidding app
is separate and has no access to this console.

- **Clients:** display multiple registered destinations together, with the
  snapshot time, reported deliveries, daily limit, and Sheet readiness.
  Incomplete state is labelled. Unknown counts are not filled with zero.
- **Runs:** show plan, board checks, persistence, Sheet setup, and delivery
  evaluation separately. A partial or incomplete stage is not evidence of
  delivery. GitHub workflow success is never presented as proof of appended
  Sheet rows. Next, expose normalized errors and completed-run row receipts
  from the existing narrow artifacts rather than exposing raw job logs.
- **Sheet access:** design the owner-confirmed action for one selected
  spreadsheet, one exact configured service account, and Editor permission
  only where necessary for delivery. Check the signed-in Google user's
  ability to share the selected file; use file-scoped Google consent where
  supported. Check whether the permission already exists, create only the
  missing exact permission after confirmation, and verify it before displaying
  Ready. If the user cannot share the file, explain who can. Never accept
  arbitrary account recipients, grant public link access, or send private
  keys to the browser. [Google Drive sharing requirements](https://developers.google.com/workspace/drive/api/guides/manage-sharing).
- **Resources:** show the age and source of quota/usage readings, and label
  stale or unavailable data. Read the management meter, not database tables.
  Keep changes to billing, protected transfer reserve, schedules, and data
  outside the dashboard until an approved, narrowly scoped operation exists.

Before any release, verify owner-only page and endpoints, no credentials,
Sheet URLs or control capabilities in overview responses, and phone widths.
Use synthetic rows for screenshots and fixtures. No publishing, new
infrastructure, permission grants, scheduled changes or production mutations
are included in the first draft.
