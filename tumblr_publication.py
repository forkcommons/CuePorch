"""Publish a selected local video as a Tumblr Neue Post Format media block."""

import hashlib
import json
import re

from flask import abort

from media_tools import probe_video
from tiktok_business import MultipartVideo
from workspace_oauth import Config, Connection, check_provider, provider_request, response_object


API = "https://api.tumblr.com/v2"
OAUTH = Config("tumblr", "Tumblr", "https://www.tumblr.com/oauth2/authorize",
               API + "/oauth2/token", "", "basic write offline_access", pkce=False)
BLOG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
MAX_BYTES = 500_000_000


def blogs(response):
    check_provider(response)
    data = response_object(response).get("response", {})
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict) or not isinstance(user.get("blogs"), list):
        abort(502, "Tumblr did not return a blog list.")
    return {row["name"]: {"id": row["name"], "name": row["name"]}
            for row in user["blogs"] if isinstance(row, dict) and isinstance(row.get("name"), str)
            and BLOG.fullmatch(row["name"]) and row.get("admin") is True}


class BlogConnection(Connection):
    def __init__(self, tx, operator):
        super().__init__(OAUTH, tx, operator)

    def exchange(self, fields, previous_refresh=None):
        tokens = super().exchange(fields, previous_refresh)
        if previous_refresh is None:
            with provider_request("GET", API + "/user/info",
                                  headers={"Authorization": "Bearer " + tokens["access"]}) as response:
                tokens["blogs"] = blogs(response)
        return tokens

    def refresh(self, saved):
        return super().refresh(saved) | {"blogs": saved["blogs"]}

    def pages(self, con):
        row = self.connection(con)
        return self.tokens(row)["blogs"] if row else {}


def post(connection, revision, metadata, path, size, digest):
    blog = metadata["company"]
    with connection.api(revision, "GET", API + "/user/info") as response:
        if blog not in blogs(response):
            abort(403, "The connected Tumblr account no longer administers this blog.")
    info = probe_video(path)
    if not info.get("width") or not info.get("height"):
        abort(422, "The selected cut has no readable video stream.")
    media = {"type": "video/mp4", "identifier": "clip", "width": info["width"], "height": info["height"]}
    blocks = [{"type": "text", "text": metadata["title"]}, {"type": "video", "media": media}]
    if metadata["description"]:
        blocks.append({"type": "text", "text": metadata["description"]})
    with path.open("rb") as source:
        if path.stat().st_size != size or hashlib.file_digest(source, "sha256").hexdigest() != digest:
            abort(409, "The retained video no longer matches this cut.")
        payload = MultipartVideo(source, size, {"json": json.dumps({"content": blocks, "state": "published"})},
                                 "video/mp4", file_field="clip", json_field="json")
        with connection.api(revision, "POST", API + "/blog/" + blog + "/posts",
                            headers={"Content-Type": payload.content_type}, before_send=lambda: source.seek(0),
                            data=payload) as response:
            if response.status_code != 201:
                if response.status_code == 200:
                    abort(502, "Tumblr did not confirm a new post.")
                check_provider(response)
            result = response_object(response).get("response")
            post_id = str(result.get("id_string") or result.get("id") or "") if isinstance(result, dict) else ""
            if not re.fullmatch(r"[1-9][0-9]{0,19}", post_id):
                abort(502, "Tumblr returned no usable post identifier.")
            return post_id
