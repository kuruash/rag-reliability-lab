from fastapi import FastAPI
from fastapi.testclient import TestClient

from rag_lab.config import Settings
from rag_lab.main import configure_cors

app = FastAPI()
configure_cors(
    app,
    Settings(environment="test", cors_allowed_origins="http://localhost:5173"),
)


@app.get("/health/live")
def health_live() -> dict[str, str]:
    return {"status": "ok"}


client = TestClient(app)


def test_allowed_frontend_origin_receives_cors_headers() -> None:
    response = client.get("/health/live", headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in response.headers


def test_disallowed_origin_does_not_receive_cors_access() -> None:
    response = client.get("/health/live", headers={"Origin": "http://evil.example"})

    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers


def test_authorization_preflight_is_allowed_only_for_configured_origin() -> None:
    response = client.options(
        "/api/v1/search",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.headers["access-control-allow-methods"] == "GET, POST, PUT, DELETE, OPTIONS"
    assert "authorization" in response.headers["access-control-allow-headers"].lower()
    assert "content-type" in response.headers["access-control-allow-headers"].lower()


def test_disallowed_origin_fails_authorization_preflight() -> None:
    response = client.options(
        "/api/v1/search",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization",
        },
    )

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
