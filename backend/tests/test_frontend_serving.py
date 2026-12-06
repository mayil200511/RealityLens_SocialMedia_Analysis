from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_frontend_pages_and_assets_are_served_by_fastapi() -> None:
    for route, marker in (
        ("/", "RealityLens"),
        ("/auth.html", "Create your account"),
        ("/dashboard.html", "RealityLens | Workspace"),
    ):
        response = client.get(route)
        assert response.status_code == 200
        assert marker in response.text

    config = client.get("/scripts/config.js")
    assert config.status_code == 200
    assert "REALITYLENS_API_BASE" in config.text
    assert client.get("/styles/landing.css").status_code == 200


def test_api_routes_are_not_shadowed_by_frontend_static_mounts() -> None:
    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["data"]["status"] == "ok"

    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    assert "/api/v1/auth/register" in paths
    assert "/api/v1/query-understanding" in paths
    assert "/api/v1/analysis-drafts" in paths


def test_api_stage_timing_log_uses_route_template(caplog) -> None:
    with caplog.at_level("INFO", logger="app.main"):
        response = client.get("/api/v1/health")
    assert response.status_code == 200
    assert "analysis_stage_timing stage=api./api/v1/health method=GET status=200 duration_ms=" in caplog.text
