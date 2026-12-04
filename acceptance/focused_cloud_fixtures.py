"""Loopback contract fixtures for the installed cloud-storage checks."""

import base64
import hashlib
import json
from flask import Flask, Response, redirect, request


PROVIDERS = {
    "dropbox": ({"api.dropboxapi.com:443", "content.dropboxapi.com:443"},
                "Dropbox", "www.dropbox.com", "Dropbox screening.mp4", "id:screening"),
    "box": ({"api.box.com:443", "dl.boxcloud.com:443"},
            "Box", "account.box.com", "Box screening.mp4", "12"),
}


def create_fixture(provider, calls, media, filename, item):
    fixture = Flask(provider)
    dropbox = provider == "dropbox"
    revision = "aaaaa0000000000000099" if dropbox else "721"

    def payload():
        calls["downloads"] += 1
        return media[:-1] + bytes([media[-1] ^ 1]) if calls["tamper"] else media

    @fixture.post("/oauth2/token")
    def token():
        assert request.form["client_id"] == "fixture-client"
        assert request.form["client_secret"] == "fixture-secret"
        if dropbox:
            verifier = hashlib.sha256(request.form["code_verifier"].encode()).digest()
            assert base64.urlsafe_b64encode(verifier).decode().rstrip("=") == calls["challenge"]
        return dict(access_token="fixture-access", refresh_token="fixture-refresh", expires_in=3600,
                    token_type="Bearer", scope="files.metadata.read files.content.read" if dropbox else "root_readwrite")

    @fixture.before_request
    def bearer():
        if request.path.startswith(("/2/", "/2.0/")):
            assert request.headers["Authorization"] == "Bearer fixture-access"

    @fixture.post("/oauth2/revoke")
    @fixture.post("/2/auth/token/revoke")
    def revoke():
        if not dropbox:
            assert request.form["token"] == "fixture-refresh"
        calls["revoked"] = True
        return "", 200

    if dropbox:
        row = {".tag": "file", "name": filename, "id": item, "rev": revision, "size": len(media),
               "content_hash": hashlib.sha256(hashlib.sha256(media).digest()).hexdigest()}

        @fixture.post("/2/files/list_folder")
        def dropbox_listing():
            return dict(entries=[row], cursor="fixture-end", has_more=False)

        @fixture.post("/2/files/get_metadata")
        def dropbox_metadata():
            assert request.json["path"] == item
            return row

        @fixture.post("/2/files/download")
        def dropbox_download():
            assert json.loads(request.headers["Dropbox-API-Arg"])["path"] == "rev:" + revision
            return Response(payload(), mimetype="application/octet-stream")
    else:
        row = dict(id=item, type="file", name=filename, item_status="active",
                   file_version={"id": revision}, size=len(media), is_download_available=True,
                   permissions={"can_download": True}, sha1=hashlib.sha1(media, usedforsecurity=False).hexdigest())

        @fixture.get("/2.0/folders/0/items")
        def box_listing():
            return dict(entries=[row], next_marker=None)

        @fixture.get("/2.0/files/12")
        def box_metadata():
            assert "file_version" in request.args["fields"]
            return row

        @fixture.get("/2.0/files/12/content")
        def box_download():
            assert request.args["version"] == revision
            return redirect("https://dl.boxcloud.com/d/1/selected-version/download")

        @fixture.get("/d/1/selected-version/download")
        def box_cdn():
            assert "Authorization" not in request.headers
            calls["cdn_bearer_withheld"] = True
            return Response(payload(), mimetype="application/octet-stream")

    return fixture
