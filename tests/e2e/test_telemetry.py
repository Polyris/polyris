"""
E2E Tests — Settings → Telemetry (ADR #143 §5): GET and PUT /api/telemetry.

The PUT changes the platform's setting; each test that writes puts back the
setting it found, or ``disable`` when there was none (a row with no setting
sends nothing, and ``disable`` sends nothing either). A first ``enable`` writes
the installation id for good, so the tests write ``enable`` only where the
platform already had it.
"""

import pytest

from polyris import telemetry

STATE_KEYS = {"setting", "installation_id", "last_ping", "next_ping_at", "next_ping", "next_ping_error", "link"}


@pytest.fixture
def restore(api):
    """The setting as found, put back after the test."""
    before = api.get("/api/telemetry")["body"].get("setting")
    yield before
    api.put("/api/telemetry", {"setting": before or "disable"})


class TestGetTelemetry:
    def test_returns_200_with_the_state_the_page_shows(self, api):
        resp = api.get("/api/telemetry")
        assert resp["status"] == 200
        assert set(resp["body"]) == STATE_KEYS
        assert resp["body"]["link"] == telemetry.LINK

    def test_the_next_ping_carries_every_field(self, api):
        body = api.get("/api/telemetry")["body"]
        assert body["next_ping_error"] is None, body["next_ping_error"]
        assert list(body["next_ping"]) == list(telemetry.FIELDS)
        assert body["next_ping"]["schema_version"] == telemetry.SCHEMA_VERSION


class TestPutTelemetry:
    def test_disable_is_written_and_no_ping_is_due(self, api, restore):
        resp = api.put("/api/telemetry", {"setting": "disable"})
        assert resp["status"] == 200
        assert resp["body"]["setting"] == "disable" and resp["body"]["next_ping_at"] is None
        assert api.get("/api/telemetry")["body"]["setting"] == "disable"

    def test_enable_keeps_the_installation_id(self, api, restore):
        if restore != "enable":
            pytest.skip("a first enable writes the installation id for good: run on a platform with telemetry on")
        before = api.get("/api/telemetry")["body"]["installation_id"]
        resp = api.put("/api/telemetry", {"setting": "enable"})
        assert resp["status"] == 200 and resp["body"]["installation_id"] == before

    @pytest.mark.parametrize("body", [{}, {"setting": "on"}, {"setting": None}])
    def test_any_other_setting_is_400(self, api, body):
        assert api.put("/api/telemetry", body)["status"] == 400
