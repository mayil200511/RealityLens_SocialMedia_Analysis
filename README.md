# RealityLens

Clean runnable project package based on the supplied source archive.

## Structure
- `backend/app/`: FastAPI API, authentication, query understanding, collectors, analyzers, summaries, database and worker.
- `backend/app/migrations/`: Alembic migration environment and guarded migration history.
- `backend/tests/`: backend tests.
- `frontend/`: landing page, login/register/OTP, dashboard and analysis workspace.
- `frontend/tests/`: frontend regression tests.
- `models/sentiment/indic_sentiment_36m/`: local Indic sentiment model and license/notice.
- `.env.example`: safe configuration template.

## Requirements
Python 3.11+, PostgreSQL, Node.js. For real email OTP, configure SMTP. For hosted AI summaries, configure an OpenRouter API key. YouTube stays default-deny unless the project's external approval evidence is properly verified.

## Setup (Windows PowerShell)
1. `py -3.11 -m venv .venv`
2. `.venv\\Scripts\\Activate.ps1`
3. `pip install -e ".[dev]"`
4. Copy `.env.example` to `.env` and set the PostgreSQL URL and a strong random `REALITYLENS_AUTH_SECRET_KEY`. Set SMTP values for OTP delivery.
5. Create a dedicated development database and review `backend/MIGRATIONS.md` and migration ownership safeguards before applying migrations. Never use a production or unrelated database.
6. Start API from project root: `uvicorn app.main:app --app-dir backend --reload`
7. Start frontend in a second terminal: `cd frontend; node dev-server.cjs`
8. Start worker in a third terminal: `python -m app.worker.runner` with `backend` on PYTHONPATH / run from backend after activating the root venv.

## Tests
- Backend: `pytest`
- Optional Indic 36M model integration: install `pip install -e ".[indic-sentiment]"`, then run `python -m pytest backend/tests/test_indic_youtube_sentiment.py -m indic_model -q`.
- Frontend: `cd frontend; node --test tests/*.test.cjs`

The Indic 36M classifier is an optional backend capability. Install its dependencies in the hosted backend environment with `pip install -e ".[indic-sentiment]"`, and make the local model files available to that backend before enabling Advanced Multilingual Sentiment Analysis. Browser users do not install Python packages or download model files. Standard backend tests skip only the real-model integration check when its optional dependencies are unavailable; fake-classifier unit tests remain in the standard suite.

The pytest temporary directory is configured within the project to avoid the Windows profile-temp permission problem.

## Notes
The source code is preserved rather than rewritten wholesale, to avoid breaking API, database and policy contracts without full live integration verification. Read `KNOWN_LIMITATIONS.md` before deployment.
