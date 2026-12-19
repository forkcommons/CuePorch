"""Verify Vimeo account/video form definitions and remaining event settings."""

from contextlib import ExitStack, closing
import csv
import io
import json
import secrets
import sqlite3

from cueporch import work_id
from institution import create_app
import library_registration
import vimeo_transfer


def build_workspace(tmp_path, monkeypatch, works=None, events=None):
    home = tmp_path / "collection"
    (home / "objects").mkdir(parents=True)
    (home / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": works or []}), encoding="utf-8"
    )
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    vimeo = tmp_path / "workspace-vimeo"
    vimeo.mkdir()
    (vimeo / "migration.json").write_text(
        json.dumps({"institution": "station", "source": "https://api.vimeo.com",
                    "account": "/users/10"}),
        encoding="utf-8",
    )
    manifest = {
        "institution": "station", "schema": 1,
        "works": works or [],
        "showcases": [], "channels": [], "groups": [], "folders": [],
        "live_event_archives": events or [],
        "source_profile": {"name": "Station"},
    }
    (vimeo / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "workspace-vimeo-progress.json").write_text(json.dumps({"state": "transferred"}), encoding="utf-8")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    app = create_app(home, database, operator, "station")
    return app, database, operator, {"Authorization": f"Bearer {operator}"}


def account_definition(fields=None):
    return {
        "version": 1,
        "source": "/users/10/lead_capture_form",
        "form": {
            "email": "required",
            "enabled": True,
            "heading": "Council updates",
            "description": "Join the station's contact list.",
            "privacy_url": "https://council.example/privacy",
            "first_name": "required",
            "last_name": "optional",
            "layout": "steps",
            "fields": fields if fields is not None else [
                {"type": "checkbox", "label": "I agree to the council's terms", "required": True,
                 "link": "https://council.example/terms"},
                {"type": "checkbox", "label": "Send me screening updates", "required": False},
                {"type": "select", "label": "District", "options": ["North", "South"], "required": True},
                {"type": "text", "label": "Organization", "required": False},
                {"type": "description", "label": "Seats are limited."},
                {"type": "hidden", "label": "Source", "parameter": "source", "default_value": "vimeo"},
            ],
        },
    }


def test_account_form_import_requires_owner_and_promotes_in_transaction(tmp_path, monkeypatch):
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        invitation = client.post(
            "/api/team/invitations",
            headers=auth | {"X-CuePorch-Team": "1"},
            json={"email": "account-form-admin@example.test", "role": "admin"},
        )
        assert invitation.status_code == 201, invitation.get_data(as_text=True)
        admin = app.test_client()
        joined = admin.post(
            "/api/team/join",
            headers={"X-CuePorch-Team": "1"},
            json={
                "invitation": invitation.get_json()["path"].split("#", 1)[1],
                "name": "Account form administrator",
                "password": "Testing account form ownership",
            },
        )
        assert joined.status_code == 201, joined.get_data(as_text=True)
        admin_headers = {
            "X-CuePorch-Team": "1",
            "Authorization": "Bearer team-session",
        }
        assert admin.get("/api/migration/account-form", headers=admin_headers).status_code == 200
        denied = admin.post(
            "/api/migration/account-form",
            headers=admin_headers,
            json=account_definition(),
        )
        assert denied.status_code == 403
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT count(*) FROM vimeo_account_form").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM viewer_form_preset").fetchone()[0] == 0
            assert db.execute(
                "SELECT count(*) FROM workspace_preset WHERE kind='registration'"
            ).fetchone()[0] == 0

        loaded = client.post(
            "/api/migration/account-form",
            headers=auth,
            json=account_definition(),
        )
        assert loaded.status_code == 201, loaded.get_data(as_text=True)
        expected = library_registration.vimeo_account_form_preset_name("/users/10")
        assert loaded.get_json()["preset_name"] == expected
        with closing(sqlite3.connect(database)) as db:
            db.row_factory = sqlite3.Row
            assert db.execute("SELECT count(*) FROM vimeo_account_form").fetchone()[0] == 1
            legacy = db.execute(
                "SELECT settings FROM viewer_form_preset WHERE name=?", (expected,)
            ).fetchone()
            assert legacy is not None
            assert json.loads(legacy["settings"])["heading"] == "Council updates"
            unified = db.execute(
                """SELECT settings,legacy_key FROM workspace_preset
                   WHERE kind='registration' AND name=?""",
                (expected,),
            ).fetchone()
            assert unified is not None
            assert unified["legacy_key"] == "registration:" + expected
            assert json.loads(unified["settings"])["heading"] == "Council updates"


def test_account_lead_capture_form_import_preset_and_reconciliation(tmp_path, monkeypatch):
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        assert client.get("/api/migration/account-form").status_code == 403
        assert client.post("/api/migration/account-form", json=account_definition()).status_code == 403

        initial = client.get("/api/migration/account-form", headers=auth)
        assert initial.status_code == 200
        initial_data = initial.get_json()
        assert initial_data["imported"] is False
        assert initial_data["source"] == "/users/10/lead_capture_form"
        assert initial_data["preset_name"] is None

        migration = client.get("/api/migration", headers=auth).get_json()
        assert migration["account_form"]["imported"] is False
        resources = client.get("/api/migration/resources.csv", headers=auth)
        assert resources.status_code == 200
        resource_rows = list(csv.DictReader(io.StringIO(resources.get_data(as_text=True))))
        account_form_row = next(row for row in resource_rows
                                if row["resource"] == "form" and row["source_id"] == "10")
        assert account_form_row["state"] == "owner export needed"

        document = account_definition()
        assert client.post("/api/migration/account-form", headers=auth,
                           json=document | {"version": 2}).status_code == 422
        assert client.post("/api/migration/account-form", headers=auth,
                           json=document | {"source": "/users/99/lead_capture_form"}).status_code == 409
        bad_field = account_definition([{"type": "number", "label": "Age", "required": False}])
        assert client.post("/api/migration/account-form", headers=auth, json=bad_field).status_code == 422
        missing_required = account_definition([{"type": "checkbox", "label": "Consent"}])
        assert client.post("/api/migration/account-form", headers=auth,
                           json=missing_required).status_code == 422
        unsupported = account_definition()
        unsupported["form"]["conditional_logic"] = {"field": "field_vimeo_1"}
        assert client.post("/api/migration/account-form", headers=auth, json=unsupported).status_code == 422

        loaded = client.post("/api/migration/account-form", headers=auth, json=document)
        assert loaded.status_code == 201, loaded.get_data(as_text=True)
        saved = loaded.get_json()
        assert saved["imported"] is True
        assert saved["source_enabled"] is True
        assert saved["preset_name"] == "Vimeo lead-capture form (10)"
        assert saved["field_count"] == 6
        settings = saved["settings"]
        assert settings["enabled"] is False
        assert settings["heading"] == "Council updates"
        assert settings["privacy_url"] == "https://council.example/privacy"
        assert (settings["first_name"], settings["last_name"]) == ("required", "optional")
        assert [field["required"] for field in settings["fields"]] == [True, False, True, False, False, False]
        assert settings["fields"][0]["link"] == "https://council.example/terms"
        assert settings["fields"][5]["parameter"] == "source"
        assert settings["fields"][5]["default_value"] == "vimeo"

        fetched = client.get("/api/migration/account-form", headers=auth).get_json()
        assert fetched == saved
        with sqlite3.connect(database) as con:
            preset = con.execute("SELECT settings FROM viewer_form_preset WHERE name=?",
                                 ("Vimeo lead-capture form (10)",)).fetchone()
            assert preset is not None
            assert json.loads(preset[0])["heading"] == "Council updates"

        migration = client.get("/api/migration", headers=auth).get_json()
        assert migration["account_form"]["imported"] is True
        assert migration["account_form"]["field_count"] == 6

        resources = client.get("/api/migration/resources.csv", headers=auth)
        resource_rows = list(csv.DictReader(io.StringIO(resources.get_data(as_text=True))))
        account_form_row = next(row for row in resource_rows
                                if row["resource"] == "form" and row["source_id"] == "10")
        assert account_form_row["state"] == "configured locally"
        assert "6 custom fields" in account_form_row["detail"]
        assert "Vimeo lead-capture form (10)" in account_form_row["detail"]

        report = client.get("/api/migration/dispositions.json?resource=form", headers=auth).get_json()
        form_row = next(row for row in report["rows"]
                        if row["source_id"] == "10" and row["title"] == "Vimeo account lead-capture form")
        assert form_row["category"] == "migrated"
        assert form_row["source_uri"] == "/users/10/lead_capture_form"
        assert form_row["destination_id"] == ""

        updated_document = account_definition([{"type": "text", "label": "Role", "required": True}])
        updated = client.post("/api/migration/account-form", headers=auth, json=updated_document)
        assert updated.status_code == 201
        assert updated.get_json()["field_count"] == 1
        assert updated.get_json()["revision"] != saved["revision"]


def test_video_level_form_definition_and_migration_source(tmp_path, monkeypatch):
    uid = work_id("station", "vimeo", "71")
    work = {"id": uid, "provider": "vimeo", "source_id": "71", "title": "Opening night",
            "asset_type": "video", "disposition": "transferred", "files": []}
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch, works=[work])
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()
        endpoint = f"/api/library/work/{uid}/registration"
        assert client.post(endpoint, json=account_definition()).status_code == 403
        config = client.get(endpoint, headers=auth)
        assert config.status_code == 200, config.get_data(as_text=True)
        config_data = config.get_json()
        assert config_data["vimeo_source"] == "/videos/71"
        assert config_data["vimeo_history"] is True
        assert config_data["revision"] is None
        assert library_registration.vimeo_account_form_preset_name("/users/10") not in config_data["presets"]

        form = {
            "email": "required", "enabled": True, "heading": "Register for opening night",
            "description": "Reserve your seat.", "privacy_url": "https://council.example/privacy",
            "first_name": "required", "last_name": "off", "timing": "after", "time_seconds": 0,
            "fields": [
                {"type": "checkbox", "label": "I agree to the attendance terms", "required": True,
                 "link": "https://council.example/terms"},
                {"type": "text", "label": "Organization", "required": False},
            ],
        }
        document = {"version": 1, "source": "/videos/71", "form": form}
        loaded = client.post(endpoint, headers=auth, json=document)
        assert loaded.status_code == 200, loaded.get_data(as_text=True)
        payload = loaded.get_json()
        assert payload["source_enabled"] is True
        assert payload["settings"]["enabled"] is False
        assert payload["settings"]["timing"] == "after"
        assert [field["required"] for field in payload["settings"]["fields"]] == [True, False]
        assert payload["settings"]["fields"][0]["link"] == "https://council.example/terms"
        assert payload["settings"]["privacy_url"] == "https://council.example/privacy"
        wrong = document | {"source": "/videos/72"}
        assert client.post(endpoint, headers=auth, json=wrong).status_code == 409
        unsupported = {"version": 1, "source": "/videos/71", "form": form | {
            "fields": [{"type": "checkbox", "label": "Consent", "required": True,
                        "display_logic": "email contains @council.example"}]}}
        assert client.post(endpoint, headers=auth, json=unsupported).status_code == 422
        assert client.get(endpoint, headers=auth).get_json()["revision"] is None

        saved = client.put(endpoint, headers=auth, json=dict(
            revision=config_data["revision"], settings=payload["settings"] | {"enabled": True}))
        assert saved.status_code == 200, saved.get_data(as_text=True)
        assert saved.get_json()["settings"]["enabled"] is True
        resources = client.get("/api/migration/resources.csv", headers=auth)
        rows = list(csv.DictReader(io.StringIO(resources.get_data(as_text=True))))
        video_form = next(row for row in rows if row["resource"] == "form" and row["source_id"] == "71")
        assert (video_form["state"], video_form["destination_id"]) == ("configured locally", uid)
        report = client.get("/api/migration/dispositions.json?resource=form", headers=auth).get_json()
        row = next(item for item in report["rows"] if item["source_id"] == "71")
        assert row["source_uri"] == "/videos/71"
        assert row["category"] == "migrated"


class FakeEventSource:
    base = "https://api.vimeo.com"

    def __init__(self, events, reject_registration=False):
        self.events = events
        self.reject_registration = reject_registration
        self.calls = []

    def pages(self, path, fields=None):
        self.calls.append((path, fields or ""))
        if self.reject_registration and "has_registration" in (fields or ""):
            raise vimeo_transfer.SourceFailure(400)
        return iter(self.events)


def test_event_inventory_maps_remaining_settings_and_vimeo_only_boundary(monkeypatch):
    event = {
        "uri": "/users/10/live_events/801",
        "title": "Council live",
        "stream_privacy": {"view": "team"},
        "stream_description": "Council meeting",
        "preferred_stream_method": "encoder",
        "latency": "low",
        "chat_enabled": True,
        "dvr": False,
        "auto_cc_enabled": True,
        "auto_cc_language": "fr",
        "has_forced_lead_capture_form": True,
        "schedule": {
            "start_time": "2030-01-07T10:00:00-07:00",
            "end_time": "2030-01-07T11:00:00-07:00",
            "time_zone": "America/Denver",
            "rrule": "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=4",
        },
        "recordings": [{"uri": "/videos/71", "title": "Council replay",
                        "streamed_on": "2026-11-03T18:30:45.125-07:00"}],
    }
    source = FakeEventSource([event])
    inventory, issue = vimeo_transfer.live_event_archive_inventory("station", source, "/users/10", {"71"})
    assert issue is None
    saved, = inventory
    assert saved["source_id"] == "801"
    assert saved["source_visibility"] == "team"
    assert saved["method"] == "encoder"
    assert saved["latency"] == "low"
    assert saved["chat_enabled"] is True
    assert saved["dvr_enabled"] is False
    assert saved["captions"] == {"enabled": True, "language": "fr"}
    assert saved["registration_form"] is True
    assert saved["registration_required"] is True
    assert saved["schedule"]["repeat"] == "weeks"
    assert saved["recordings"][0]["work"] == work_id("station", "vimeo", "71")
    assert any("Vimeo reports required registration." in text for text in saved["issues"])
    assert any("Vimeo-only form logic" in text for text in saved["issues"])
    assert any("capacity or waitlist" in text for text in saved["issues"])
    assert "stream_privacy.view" in source.calls[0][1]
    assert "has_forced_lead_capture_form" in source.calls[0][1]

    optional_source = FakeEventSource([event | {"has_forced_lead_capture_form": False,
                                                "has_registration": True}])
    optional_inventory, _ = vimeo_transfer.live_event_archive_inventory(
        "station", optional_source, "/users/10", set())
    assert optional_inventory[0]["registration_form"] is True
    assert "registration_required" not in optional_inventory[0]
    assert any("Vimeo reports a registration form." in text for text in optional_inventory[0]["issues"])

    retry_source = FakeEventSource([event | {"has_registration": None,
                                             "has_forced_lead_capture_form": None}],
                                   reject_registration=True)
    retried, retry_issue = vimeo_transfer.live_event_archive_inventory(
        "station", retry_source, "/users/10", set())
    assert retry_issue is None
    assert len(retry_source.calls) == 2
    assert "has_registration" not in retry_source.calls[1][1]
    assert "registration_form" not in retried[0]
    assert not any("registration" in text for text in retried[0]["issues"])
