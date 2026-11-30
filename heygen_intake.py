"""Read finished HeyGen videos using a service-held API key."""

import hashlib
import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

import requests
from flask import abort

from library_upload import max_upload_bytes
from team_accounts import MANAGERS
from workspace_oauth import check_provider, provider_request, response_object


API = "https://api.heygen.com/v3/videos"
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def authorize_actor(con, actor):
    if actor.startswith("team:"):
        member = con.execute("SELECT role FROM team_member WHERE id=? AND removed IS NULL",
                             (actor.removeprefix("team:"),)).fetchone()
        if not member or member["role"] not in MANAGERS:
            abort(403, "A workspace manager must resume HeyGen sync.")


def media_url(url):
    if isinstance(url, str):
        try:
            target = urlsplit(url)
            if (target.scheme == "https" and target.port in (None, 443) and target.username is None
                    and target.password is None and not target.fragment and target.path.startswith("/")
                    and re.fullmatch(r"(?:[a-z0-9-]+\.)+heygen\.ai", target.hostname or "")):
                return url
        except ValueError:
            pass
    abort(502, "HeyGen returned an unexpected download address.")


class Source:
    config = SimpleNamespace(key="heygen", name="HeyGen")

    def __init__(self, key):
        self._key = key.strip()
        self.configured = bool(self._key)
        self.revision = hashlib.sha256(self._key.encode()).hexdigest() if self.configured else None

    def authorize(self, con, revision):
        if not self.configured or revision != self.revision:
            abort(409, "Configure the HeyGen API key and start sync again.")

    def read(self, revision, url, **params):
        self.authorize(None, revision)
        with provider_request("GET", url, headers={"X-Api-Key": self._key}, params=params) as response:
            if response.status_code == 401:
                abort(403, "HeyGen did not accept the configured API key.")
            check_provider(response)
            return response_object(response)

    def changes(self, watch):
        cursor = watch["cursor"]
        result = self.read(watch["connection"], API, limit=100, **({"token": cursor} if cursor else {}))
        rows, more, following = (result.get(field) for field in ("data", "has_more", "next_token"))
        if not isinstance(rows, list) or len(rows) > 100 or type(more) is not bool or (
                more and (not isinstance(following, str) or not 1 <= len(following) <= 2048 or following == cursor)):
            abort(502, "HeyGen returned an invalid video listing.")
        return dict(entries=rows, has_more=more, cursor=following if more else "")

    def ingest(self, import_video, revision, actor, entry, folder, authorize):
        identity = entry["id"]
        record = self.read(revision, API + "/" + identity).get("data")
        if not isinstance(record, dict) or record.get("id") != identity or record.get("status") != "completed":
            abort(422, "HeyGen did not return a completed video for this item.")
        url = media_url(record.get("video_url"))

        def save(destination):
            with provider_request("GET", url, stream=True) as download:
                check_provider(download)
                declared = download.headers.get("Content-Length")
                size = int(declared) if declared and re.fullmatch(r"[0-9]{1,20}", declared) else None
                limit = max_upload_bytes()
                if size is not None and not 0 < size <= limit:
                    abort(413, "The video exceeds the workspace upload limit or is empty.")
                total = 0
                try:
                    with destination.open("wb") as stream:
                        for chunk in download.iter_content(chunk_size=1024 * 1024):
                            total += len(chunk)
                            if total > limit:
                                abort(413, "The video exceeds the workspace upload limit.")
                            if size is not None and total > size:
                                abort(502, "The HeyGen transfer did not match the declared size.")
                            stream.write(chunk)
                except requests.RequestException:
                    abort(502, "HeyGen interrupted the video transfer. Try again.")
                if not total or (size is not None and total != size):
                    abort(502, "The HeyGen video transfer was empty or incomplete.")

        def authorize_commit(con):
            authorize(con)
            authorize_actor(con, actor)

        upload_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"cueporch/heygen/{identity}"))
        return import_video(actor, upload_id, entry["name"] + ".mp4", folder, save, authorize_commit,
                            privacy=entry["visibility"], comments=entry["comments"])


def queue_entry(row, watch):
    if not isinstance(row, dict) or row.get("status") != "completed":
        return None
    identity = row.get("id")
    if not isinstance(identity, str) or not VIDEO_ID.fullmatch(identity):
        return None
    options = json.loads(watch["source"])
    completed = row.get("completed_at")
    if options["mode"] == "new" and (type(completed) is not int or completed < watch["started"]):
        return None
    title = row.get("title")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", title).strip(" .")[:128] if isinstance(title, str) else ""
    return dict(id=identity, rev=identity, name=name or identity,
                visibility=options["visibility"], comments=options["comments"])
