"""Verify operator-published policy links on the anonymous account screen."""
import json
from contextlib import ExitStack

from institution import create_app


def test_policy_links_on_sign_up(tmp_path):
    operator = "a" * 40
    (tmp_path / "manifest.json").write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    app = create_app(tmp_path, tmp_path / "station.db", operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        c = app.test_client()
        endpoint = "/api/team/settings"
        headers = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
        def save(revision, **fields):
            return c.put(endpoint, headers=headers, data=dict(name="Station", accent="#112233", revision=revision, **fields),
                         content_type="multipart/form-data")
        assert b'aria-label="Workspace policies"' not in c.get("/account").data
        assert c.put(endpoint).status_code == 403
        urls = dict(privacy="https://station.example/privacy", terms="https://station.example/terms",
                    privacy_choices="https://station.example/privacy-choices",
                    us_state_privacy="https://station.example/us-state-privacy",
                    copyright="https://station.example/copyright", cookies="https://station.example/cookies")
        saved = save("", **urls)
        assert saved.status_code == 200 and saved.json["policy_links"] == urls
        page = c.get("/account")
        assert page.status_code == 200
        assert all(f'href="{url}"'.encode() in page.data for url in urls.values())
        nav = c.get("/team/security")
        assert nav.status_code == 200
        for address in urls.values():
            expected = f'href="{address}" rel="noreferrer"'.encode()
            assert expected in page.data and expected in nav.data
        assert save("", privacy="").status_code == 409
        revision = saved.json["revision"]
        assert save(revision, privacy="", terms="javascript:alert(1)").status_code == 422
        assert c.get(endpoint, headers=headers).json["policy_links"] == urls
        assert save(revision, privacy="").json["policy_links"] == {key: url for key, url in urls.items() if key != "privacy"}
        page = c.get("/account")
        assert f'href="{urls["privacy"]}"'.encode() not in page.data and urls["terms"].encode() in page.data
