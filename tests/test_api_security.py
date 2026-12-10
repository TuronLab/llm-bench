"""The API starts local commands, so a web page or another machine must not be able to reach it."""

from __future__ import annotations

from fastapi.testclient import TestClient

from apps.api.app.core.config import parse_list
from apps.api.app.main import app

LOCAL = TestClient(app, base_url="http://localhost:8000")


def _preflight(origin: str):
    return LOCAL.options(
        "/api/v1/experiments",
        headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type"},
    )


def test_the_dashboard_origins_may_call_the_api():
    for origin in ("http://localhost:5173", "http://localhost:3000"):
        response = _preflight(origin)
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == origin


def test_another_website_gets_no_cross_origin_permission():
    response = _preflight("https://evil.example")

    assert "access-control-allow-origin" not in response.headers
    assert response.status_code == 400


def test_cookies_and_credentials_are_never_allowed_cross_origin():
    response = _preflight("http://localhost:5173")

    assert "access-control-allow-credentials" not in response.headers


def test_a_request_for_a_foreign_host_name_is_refused():
    """A DNS-rebinding page reaches the API under its own host name, which must not be served."""
    response = LOCAL.get("/health", headers={"Host": "evil.example"})

    assert response.status_code == 400


def test_the_local_host_names_are_served():
    for host in ("localhost:8000", "127.0.0.1:8000", "localhost"):
        assert LOCAL.get("/health", headers={"Host": host}).status_code == 200


def test_a_list_setting_is_split_on_commas_and_trimmed():
    assert parse_list(" a, b ,,c ") == ["a", "b", "c"]
    assert parse_list("") == []


def test_the_servers_the_api_started_are_stopped_when_it_shuts_down():
    """uvicorn re-raises SIGTERM with the default action after shutting down, which skips `atexit`."""
    from unittest.mock import patch

    with patch("apps.api.app.main.stop_all") as stop_all:
        with TestClient(app, base_url="http://localhost:8000") as client:
            assert client.get("/health").status_code == 200
            stop_all.assert_not_called()

    stop_all.assert_called_once_with()


# --- a page on another site can send a "simple" request without asking the browser's permission --------


def test_a_state_changing_request_from_another_site_is_refused_even_without_a_content_type():
    """With no Content-Type the body is still read as JSON, and the browser sends it without a preflight."""
    response = LOCAL.post("/api/v1/experiments", content=b"{}", headers={"Origin": "https://evil.example"})

    assert response.status_code == 403


def test_a_delete_from_another_site_is_refused():
    response = LOCAL.delete("/api/v1/results/m/gsm8k", headers={"Origin": "https://evil.example"})

    assert response.status_code == 403


def test_the_dashboards_own_requests_pass_the_guard():
    # 422: the body is empty, so the request got past the guard and was validated.
    response = LOCAL.post("/api/v1/experiments", content=b"{}", headers={"Origin": "http://localhost:3000"})

    assert response.status_code == 422


def test_the_cli_sends_no_origin_and_passes_the_guard():
    assert LOCAL.post("/api/v1/experiments", content=b"{}").status_code == 422


def test_reading_is_not_affected_by_the_guard():
    assert LOCAL.get("/health", headers={"Origin": "https://evil.example"}).status_code == 200


def test_a_wildcard_origin_setting_turns_the_guard_off():
    from apps.api.app.core.origin_guard import OriginGuardMiddleware

    seen = []

    async def downstream(scope, receive, send):
        seen.append(scope["path"])

    import asyncio

    scope = {"type": "http", "method": "POST", "path": "/x", "headers": [(b"origin", b"https://anything")]}
    asyncio.run(OriginGuardMiddleware(downstream, allowed_origins=["*"])(scope, None, None))

    assert seen == ["/x"]


def test_a_request_the_browser_marks_as_cross_site_is_refused_even_without_an_origin():
    """A no-cors GET (an <img>, a link) carries no Origin, but browsers say where it came from."""
    response = LOCAL.get("/health", headers={"Sec-Fetch-Site": "cross-site"})

    assert response.status_code == 403


def test_the_dashboard_is_not_cross_site_for_the_guard():
    allowed = {"Origin": "http://localhost:3000", "Sec-Fetch-Site": "cross-site"}

    assert LOCAL.get("/health", headers=allowed).status_code == 200
    for site in ("same-origin", "same-site", "none"):
        assert LOCAL.get("/health", headers={"Sec-Fetch-Site": site}).status_code == 200


def test_a_preflight_from_another_site_is_refused_and_the_dashboards_is_answered():
    ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}

    evil = LOCAL.options("/api/v1/experiments", headers={**ask, "Origin": "https://evil.example",
                                                         "Sec-Fetch-Site": "cross-site"})
    dashboard = LOCAL.options("/api/v1/experiments", headers={**ask, "Origin": "http://localhost:3000",
                                                              "Sec-Fetch-Site": "same-site"})

    assert evil.status_code == 403
    assert dashboard.status_code == 200
    assert dashboard.headers["access-control-allow-origin"] == "http://localhost:3000"
