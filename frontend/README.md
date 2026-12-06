# Local application

FastAPI serves the frontend and API from `http://127.0.0.1:8000`. Start it
from the repository root:

```powershell
..\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

The frontend uses same-origin `/api/v1` requests by default. To host it
separately, define `window.REALITYLENS_API_BASE` before `scripts/config.js` and
allow that exact origin in the backend's `REALITYLENS_CORS_ALLOWED_ORIGINS`.

