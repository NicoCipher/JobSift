# Isolated company-board discovery

Run from the repo root with the normal Python dependencies:

```sh
python -m validation.no_neon_discovery.run --skip-discovery --max-health-checks 1
```

That command is an empty offline smoke test. Remove `--skip-discovery` for a
manual public-feed discovery test on the currently implemented provider query
patterns. Use `--max-health-checks 3` for a small first run; the ceiling is 12.
The shell output is evidence only and should be reviewed separately.

The runner allows only network/runtime environment settings, forces SQLite in
a fresh temporary directory, and excludes Neon, Sheets, GitHub and other
application credentials. It discards the disposable database after each run.
Nothing changes the live provider allowlist, merges an admitted overlay into
production, or publishes a job. Do not treat an empty or failed crawl as evidence
that employers have no jobs. Production freshness, permission and dedupe checks
are unchanged.
