"""FastAPI application entry point for the new implementation."""

import logging
from pathlib import Path
from time import perf_counter

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.analyses import router as analyses_router
from app.api.analysis_drafts import router as analysis_drafts_router
from app.api.auth import router as auth_router
from app.api.users import router as users_router
from app.api.query_understanding import router as query_understanding_router
from app.core.config import get_settings
from app.core.errors import register_error_handlers
from app.schemas.common import ApiResponse, HealthData

settings = get_settings()
logger = logging.getLogger(__name__)
FRONTEND_ROOT = Path(__file__).resolve().parents[2] / "frontend"
app = FastAPI(title=settings.app_name, debug=settings.debug)


@app.middleware("http")
async def log_api_stage_duration(request: Request, call_next):
    if not request.url.path.startswith(settings.api_prefix):
        return await call_next(request)
    started_at = perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        stage = getattr(route, "path", "unmatched")
        logger.info(
            "analysis_stage_timing stage=api.%s method=%s status=%s duration_ms=%.2f",
            stage,
            request.method,
            status_code,
            (perf_counter() - started_at) * 1000,
        )

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-CSRF-Token"],
    allow_credentials=True,
)
register_error_handlers(app)
app.include_router(auth_router, prefix=settings.api_prefix)
app.include_router(analyses_router, prefix=settings.api_prefix)
app.include_router(analysis_drafts_router, prefix=settings.api_prefix)
app.include_router(users_router, prefix=settings.api_prefix)
app.include_router(query_understanding_router, prefix=settings.api_prefix)


@app.get(f"{settings.api_prefix}/health", response_model=ApiResponse[HealthData], tags=["health"])
def health_check() -> ApiResponse[HealthData]:
    """Return application liveness without connecting to the database."""
    return ApiResponse(data=HealthData(status="ok"))


@app.get("/", include_in_schema=False)
def frontend_home() -> FileResponse:
    return FileResponse(FRONTEND_ROOT / "index.html", media_type="text/html")


@app.get("/auth.html", include_in_schema=False)
def frontend_auth() -> FileResponse:
    return FileResponse(FRONTEND_ROOT / "auth.html", media_type="text/html")


@app.get("/dashboard.html", include_in_schema=False)
def frontend_dashboard() -> FileResponse:
    return FileResponse(FRONTEND_ROOT / "dashboard.html", media_type="text/html")


for static_directory in ("styles", "scripts", "assets"):
    static_path = FRONTEND_ROOT / static_directory
    if static_path.is_dir():
        app.mount(f"/{static_directory}", StaticFiles(directory=static_path), name=f"frontend-{static_directory}")
