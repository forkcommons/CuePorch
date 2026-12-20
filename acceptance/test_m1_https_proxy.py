"""Verify M1: HTTPS reverse-proxy canonical URLs and clean public page API probes."""

from contextlib import ExitStack
import json
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
import sys
from urllib.parse import quote
from uuid import uuid4

from flask import Flask
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from browser_account_security import account_cookie, secure_site
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
import network_runtime


def _init_app(tmp_path, operator):
    (tmp_path / "objects").mkdir(exist_ok=True)
    (tmp_path / "manifest.json").write_text(
        '{"institution":"station","schema":1,"works":[]}', encoding="utf-8"
    )
    return create_app(tmp_path, tmp_path / "station.sqlite", operator, "station")


def _stop_app(stack, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def _upload_public_video(client, origin, operator, tmp_path, title="Council Meeting"):
    clip = tmp_path / "clip.mp4"
    generated = run_media(
        [
            *LOCAL_FFMPEG,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=128x72",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(clip),
        ],
        timeout=15,
    )
    assert generated.returncode == 0, generated.stderr.decode(errors="replace")
    privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
    headers = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1", "Origin": origin}
    with clip.open("rb") as video:
        upload = client.post(
            "/api/library/uploads",
            data={"file": (video, title + ".mp4"), "upload_id": str(uuid4()), "privacy": json.dumps(privacy)},
            headers=headers,
            base_url=origin,
            content_type="multipart/form-data",
        )
    assert upload.status_code < 300, upload.get_data(as_text=True)
    return upload.json["id"]


def test_public_origin_precedence_and_spoof_protection(monkeypatch):
    app = Flask(__name__)

    # Configured CUEPORCH_PUBLIC_URL always wins over HTTP request URL or spoofed headers.
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "https://linuxbox.example.ts.net/")
    monkeypatch.setenv("CUEPORCH_TRUSTED_PROXIES", "172.18.0.0/16")
    with app.test_request_context(
        "/watch/work/abc",
        base_url="http://linuxbox.example.ts.net",
        environ_base={"REMOTE_ADDR": "172.18.0.5"},
        headers={"X-Forwarded-Proto": "http", "X-Forwarded-Host": "evil.example"},
    ):
        assert network_runtime.public_origin() == "https://linuxbox.example.ts.net"

    # Without CUEPORCH_PUBLIC_URL, trusted proxy headers are honored (leftmost token wins).
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    with app.test_request_context(
        "/watch/work/abc",
        base_url="http://internal:8000",
        environ_base={"REMOTE_ADDR": "172.18.0.5"},
        headers={"X-Forwarded-Proto": "https, http", "X-Forwarded-Host": "proxy.example.test, internal:8000"},
    ):
        assert network_runtime.public_origin() == "https://proxy.example.test"

    # Trusted proxy sending only X-Forwarded-Proto upgrades request.host cleanly.
    with app.test_request_context(
        "/watch/work/abc",
        base_url="http://proxy.example.test",
        environ_base={"REMOTE_ADDR": "172.18.0.5"},
        headers={"X-Forwarded-Proto": "https"},
    ):
        assert network_runtime.public_origin() == "https://proxy.example.test"

    # Untrusted peer cannot spoof X-Forwarded-Proto or X-Forwarded-Host.
    with app.test_request_context(
        "/watch/work/abc",
        base_url="http://direct.example.test:8080",
        environ_base={"REMOTE_ADDR": "198.51.100.42"},
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "spoofed.example.test"},
    ):
        assert network_runtime.public_origin() == "http://direct.example.test:8080"
        assert secure_site("", required=False) is None

    # Malformed X-Forwarded-Host values from a proxy are rejected safely.
    for bad_host in ("evil.example/path", "user@evil.example", "evil.example?x=1", "evil.example\\bad"):
        with app.test_request_context(
            "/watch/work/abc",
            base_url="http://direct.example.test",
            environ_base={"REMOTE_ADDR": "172.18.0.5"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": bad_host},
        ):
            assert network_runtime.public_origin() == "http://direct.example.test"


def test_watch_share_embed_and_metadata_use_configured_https_behind_http_proxy(tmp_path, monkeypatch):
    origin = "https://linuxbox.example.ts.net"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setenv("CUEPORCH_TRUSTED_PROXIES", "172.18.0.0/16")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator = token_urlsafe(32)
    app = _init_app(tmp_path, operator)
    client = app.test_client()

    with ExitStack() as stack:
        _stop_app(stack, app)
        uid = _upload_public_video(client, origin, operator, tmp_path)

        # Simulate Caddy terminating TLS and forwarding plain HTTP from Docker bridge IP.
        watch_resp = client.get(
            f"/watch/work/{uid}",
            base_url="http://linuxbox.example.ts.net",
            environ_overrides={"REMOTE_ADDR": "172.18.0.2"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "linuxbox.example.ts.net"},
        )
        assert watch_resp.status_code == 200
        html = watch_resp.get_data(as_text=True)

        expected_watch = f"{origin}/watch/work/{uid}"
        expected_embed = f"{origin}/embed/work/{uid}"
        assert f'value="{expected_watch}"' in html
        assert f'src="{expected_embed}"' in html
        assert f'rel="canonical" href="{expected_watch}"' in html
        assert f'property="og:url" content="{expected_watch}"' in html
        assert quote(expected_watch, safe="") in html
        assert "http://linuxbox.example.ts.net" not in html
        assert quote("http://linuxbox.example.ts.net", safe="") not in html
        assert 'data-signed-in="false"' in html

        # Embed map CSV and operator pages also emit canonical HTTPS origin.
        csv_resp = client.get(
            "/api/embed-map.csv",
            base_url="http://linuxbox.example.ts.net",
            environ_overrides={"REMOTE_ADDR": "172.18.0.2"},
            headers={"Authorization": "Bearer " + operator},
        )
        assert csv_resp.status_code == 200
        csv_text = csv_resp.get_data(as_text=True)
        assert expected_watch in csv_text and expected_embed in csv_text
        assert "http://linuxbox.example.ts.net" not in csv_text

        console_resp = client.get("/operator/library", base_url="http://linuxbox.example.ts.net")
        assert console_resp.status_code == 200
        assert f'data-public-url="{origin}"' in console_resp.get_data(as_text=True)

        details_resp = client.get(f"/operator/videos/{uid}", base_url="http://linuxbox.example.ts.net")
        assert details_resp.status_code == 200
        assert f'data-public-url="{origin}"' in details_resp.get_data(as_text=True)


def test_trusted_proxy_headers_canonicalize_without_public_url_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_TRUSTED_PROXIES", "10.42.0.10")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator = token_urlsafe(32)
    app = _init_app(tmp_path, operator)
    client = app.test_client()
    proxy_origin = "https://proxy.example.test"

    with ExitStack() as stack:
        _stop_app(stack, app)
        uid = _upload_public_video(client, "http://127.0.0.1", operator, tmp_path)

        # Trusted proxy upgrades watch, embed, social share intents, canonical, OG, and oEmbed.
        trusted = client.get(
            f"/watch/work/{uid}",
            base_url="http://127.0.0.1",
            environ_overrides={"REMOTE_ADDR": "10.42.0.10"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "proxy.example.test"},
        )
        assert trusted.status_code == 200
        html = trusted.get_data(as_text=True)
        expected_watch = f"{proxy_origin}/watch/work/{uid}"
        expected_embed = f"{proxy_origin}/embed/work/{uid}"
        assert f'value="{expected_watch}"' in html
        assert f'src="{expected_embed}"' in html
        assert f'rel="canonical" href="{expected_watch}"' in html
        assert f'property="og:url" content="{expected_watch}"' in html
        assert quote(expected_watch, safe="") in html
        assert f'{proxy_origin}/api/public/oembed?' in html

        oembed = client.get(
            f"/api/public/oembed?url={quote(expected_watch, safe='')}&format=json",
            base_url="http://127.0.0.1",
            environ_overrides={"REMOTE_ADDR": "10.42.0.10"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "proxy.example.test"},
        )
        assert oembed.status_code == 200
        assert oembed.json["provider_url"] == proxy_origin
        assert expected_embed in oembed.json["html"]

        # Event series page emits HTTPS canonical/OG metadata behind trusted proxy.
        draft = client.post(
            "/api/event-series",
            json={},
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1", "Origin": "http://127.0.0.1"},
        )
        assert draft.status_code < 300, draft.get_data(as_text=True)
        updated = client.put(
            f"/api/event-series/{draft.json['id']}",
            json={
                "revision": draft.json["revision"],
                "slug": "civic-series",
                "settings": {
                    "title": "Civic Series",
                    "description": "Public hearings",
                    "visibility": "public",
                    "custom_host": "",
                    "events": [],
                },
            },
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1", "Origin": "http://127.0.0.1"},
        )
        assert updated.status_code < 300, updated.get_data(as_text=True)
        series_resp = client.get(
            "/event-series/civic-series",
            base_url="http://127.0.0.1",
            environ_overrides={"REMOTE_ADDR": "10.42.0.10"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "proxy.example.test"},
        )
        assert series_resp.status_code == 200
        series_html = series_resp.get_data(as_text=True)
        assert f'rel="canonical" href="{proxy_origin}/event-series/civic-series"' in series_html
        assert f'property="og:url" content="{proxy_origin}/event-series/civic-series"' in series_html

        # Untrusted peer cannot poison canonical URLs or oEmbed.
        untrusted = client.get(
            f"/watch/work/{uid}",
            base_url="http://127.0.0.1",
            environ_overrides={"REMOTE_ADDR": "198.51.100.7"},
            headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example.test"},
        )
        assert untrusted.status_code == 200
        untrusted_html = untrusted.get_data(as_text=True)
        assert "evil.example.test" not in untrusted_html
        assert f'value="http://127.0.0.1/watch/work/{uid}"' in untrusted_html


def test_public_pages_skip_unauthenticated_probes_without_changing_api_401(tmp_path, monkeypatch):
    origin = "https://station.example.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    operator = token_urlsafe(32)
    app = _init_app(tmp_path, operator)
    anon = app.test_client()
    viewer = app.test_client()
    team = app.test_client()

    with ExitStack() as stack:
        _stop_app(stack, app)
        uid = _upload_public_video(anon, origin, operator, tmp_path)

        # Direct unauthenticated API semantics remain 401.
        assert anon.get(f"/api/viewer/watch-later/work/{uid}", base_url=origin).status_code == 401
        assert anon.get("/api/viewer/account", base_url=origin).status_code == 401
        assert anon.get("/api/team/account", base_url=origin).status_code == 401

        # Anonymous pages render data-signed-in="false" so client JS skips 401 probes.
        watch_html = anon.get(f"/watch/work/{uid}", base_url=origin).get_data(as_text=True)
        assert 'data-save-video data-kind="work"' in watch_html and 'data-signed-in="false"' in watch_html

        account_html = anon.get("/account", base_url=origin).get_data(as_text=True)
        assert 'id="viewerAccount"' in account_html and 'data-signed-in="false"' in account_html

        members_html = anon.get("/team/members", base_url=origin).get_data(as_text=True)
        assert 'class="operator-navigation" open data-signed-in="false"' in members_html
        assert '<nav aria-label="Team workspace navigation" data-team-navigation>' in members_html

        team_html = anon.get("/team", base_url=origin).get_data(as_text=True)
        assert 'id="teamWorkspace" data-signed-in="false"' in team_html

        # Stale/invalid cookies still render data-signed-in="false" on DB-verified pages.
        stale = token_urlsafe(32)
        scope = app.config["WORKSPACE_COOKIE_SCOPE"]
        stale_client = app.test_client()
        stale_client.set_cookie(f"{account_cookie('viewer', True)}-{scope}", stale, domain="station.example.test", secure=True)
        stale_client.set_cookie(f"{account_cookie('team', True)}-{scope}", stale, domain="station.example.test", secure=True)
        assert 'data-signed-in="false"' in stale_client.get("/account", base_url=origin).get_data(as_text=True)
        assert 'data-signed-in="false"' in stale_client.get(f"/watch/work/{uid}", base_url=origin).get_data(as_text=True)
        assert 'class="operator-navigation" open data-signed-in="false"' in stale_client.get("/team/members", base_url=origin).get_data(as_text=True)
        assert 'id="teamWorkspace" data-signed-in="false"' in stale_client.get("/team", base_url=origin).get_data(as_text=True)

        # Signed-in viewer session renders data-signed-in="true" and API returns 200.
        signup = viewer.post(
            "/api/viewer/signup",
            json={"name": "Public Viewer", "email": "viewer@example.test", "password": "long-enough-password-1"},
            headers={"X-CuePorch-Viewer": "1", "Origin": origin},
            base_url=origin,
        )
        assert signup.status_code == 201, signup.get_data(as_text=True)
        assert 'data-signed-in="true"' in viewer.get("/account", base_url=origin).get_data(as_text=True)
        assert 'data-signed-in="true"' in viewer.get(f"/watch/work/{uid}", base_url=origin).get_data(as_text=True)
        assert viewer.get(f"/api/viewer/watch-later/work/{uid}", base_url=origin).status_code == 200
        assert viewer.get("/api/viewer/account", base_url=origin).status_code == 200

        # Signed-in team session renders data-signed-in="true" and API returns 200.
        with sqlite3.connect(tmp_path / "station.sqlite") as con:
            con.execute(
                "INSERT INTO team_member(id,email,name,role,password_hash,joined,removed) VALUES(?,?,?,?,?,?,NULL)",
                ("owner-1", "owner@example.test", "Owner", "owner", generate_password_hash("long-enough-owner-1"), 0),
            )
        login = team.post(
            "/api/team/session",
            json={"email": "owner@example.test", "password": "long-enough-owner-1"},
            headers={"X-CuePorch-Team": "1", "Origin": origin},
            base_url=origin,
        )
        assert login.status_code == 200, login.get_data(as_text=True)
        assert 'class="operator-navigation" open data-signed-in="true"' in team.get("/team/members", base_url=origin).get_data(as_text=True)
        assert 'id="teamWorkspace" data-signed-in="true"' in team.get("/team", base_url=origin).get_data(as_text=True)
        assert team.get("/api/team/account", base_url=origin).status_code == 200
