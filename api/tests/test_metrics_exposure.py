from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.app.config import Settings
from api.app.main import app, mount_metrics


def test_metrics_disabled_is_the_setting_default(monkeypatch):
    # The production default, with no environment and no .env at all.
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    s = Settings(cors_allow_origins="https://app.example.com", _env_file=None)
    assert s.metrics_enabled is False


def test_app_does_not_expose_metrics_when_disabled():
    # conftest pins METRICS_ENABLED=false, so this checks the wiring:
    # setting -> mount_metrics -> no route.
    assert TestClient(app).get("/metrics/").status_code == 404


def test_mount_metrics_enabled_exposes_endpoint():
    test_app = FastAPI()
    mount_metrics(test_app, enabled=True)
    assert TestClient(test_app).get("/metrics/").status_code == 200


def test_mount_metrics_disabled_exposes_nothing():
    test_app = FastAPI()
    mount_metrics(test_app, enabled=False)
    assert TestClient(test_app).get("/metrics/").status_code == 404