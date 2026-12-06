# Known limitations and validation status

- This package preserves the supplied application source and tests; it is a clean package/reorganization, not a claim that every module has been rewritten or live-verified.
- The supplied backend test log previously showed 548 passed and 24 pytest setup errors caused by Windows profile-temp permission failure. The root pytest configuration now sets a project-local basetemp. Rerun tests on the target Windows machine.
- One existing frontend test reads a dashboard validation fixture from `backend/temp/pipeline/datasets/...`; that single JSON fixture is retained to make the regression test self-contained. Other exploratory temp scripts/datasets were excluded.
- No `.env`, credentials, database dump or live user data is included.
- YouTube collection and derived analysis remain default-deny. An API key alone is not authorization.
- Real OTP requires working SMTP configuration. OpenRouter summary generation is optional and should fall back to deterministic summaries.
- The dashboard still contains sample/placeholder metrics; do not present those as real project analytics until connected to backend metrics.
- No live PostgreSQL, SMTP, YouTube API, RSS network, browser E2E or full backend test run was performed while packaging. Verify these locally before production use.
