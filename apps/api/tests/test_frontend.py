from fastapi.testclient import TestClient

from nexus.api.main import app

client = TestClient(app)


def test_frontend_homepage_is_served() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "NEXUS AI" in response.text
    assert 'src="/web/app.js"' in response.text


def test_frontend_assets_are_served() -> None:
    script = client.get("/web/app.js")
    styles = client.get("/web/styles.css")
    assert script.status_code == 200
    assert "api/v1/production/health" in script.text
    assert styles.status_code == 200
    assert ".workspace-grid" in styles.text

def test_workbench_exposes_focused_navigation_and_activity() -> None:
    response = client.get("/")
    assert 'id="activity-panel"' in response.text
    assert 'id="activity-call"' in response.text
    assert 'id="advanced-navigation"' in response.text
    assert 'href="/web/workbench.css"' in response.text
    assert client.get("/web/workbench.css").status_code == 200
