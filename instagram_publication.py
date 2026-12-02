"""Publish a retained video as a Reel through a connected Instagram account."""

import hashlib

from flask import abort

from facebook_upload import GRAPH, PageConnection, graph_object, numeric
from workspace_oauth import Config, Connection, provider_request


OAUTH = Config(
    "instagram", "Instagram", "https://www.facebook.com/v27.0/dialog/oauth", GRAPH + "/oauth/access_token",
    "", "pages_show_list pages_read_engagement instagram_basic instagram_content_publish", pkce=False,
)
UPLOAD = "https://rupload.facebook.com/ig-api-upload/v27.0"
MAX_BYTES = 1000**3
POLL_SECONDS = 60
MAX_POLLS = 5


class InstagramConnection(PageConnection):
    def __init__(self, tx, operator):
        Connection.__init__(self, OAUTH, tx, operator)

    def exchange(self, fields, previous_refresh=None):
        pages = super().exchange(fields, previous_refresh)["pages"]
        destinations = {}
        for page, info in pages.items():
            details = self.graph_request("GET", f"{GRAPH}/{page}", info["token"],
                                         {"fields": "instagram_business_account{id,username}"})
            account = details.get("instagram_business_account")
            if account is None:
                continue
            if not isinstance(account, dict):
                abort(502, "Meta returned an invalid Instagram account.")
            identifier = numeric(account.get("id"))
            username = account.get("username")
            name = "@" + username[:30] if isinstance(username, str) and username else identifier
            destinations[identifier] = dict(name=name, token=info["token"])
        if not destinations:
            abort(403, "Connect a Facebook Page with an eligible Instagram professional account.")
        return {"pages": destinations}

    def account_token(self, revision, identifier):
        with self.tx() as con:
            pages = self.tokens(self.authorize(con, revision))["pages"]
        account = pages.get(identifier)
        if not account:
            abort(403, "The selected Instagram account is no longer connected.")
        return account["token"]


def start(connection, revision, account, caption):
    token = connection.account_token(revision, account)
    container = connection.graph_request("POST", f"{GRAPH}/{account}/media", token, data={
        "media_type": "REELS", "upload_type": "resumable", "caption": caption, "share_to_feed": "true",
    })
    return numeric(container.get("id"))


def upload(connection, revision, account, container, path, size, sha256, before_send):
    try:
        media = path.open("rb")
    except OSError:
        abort(409, "The retained Instagram video is unavailable.")
    with media:
        try:
            if path.stat().st_size != size or hashlib.file_digest(media, "sha256").hexdigest() != sha256:
                abort(409, "The retained Instagram video no longer matches its transfer record.")
            media.seek(0)
        except OSError:
            abort(409, "The retained Instagram video could not be read.")
        before_send()
        token = connection.account_token(revision, account)
        headers = {"Authorization": "OAuth " + token, "offset": "0", "file_size": str(size),
                   "Content-Type": "application/octet-stream", "Content-Length": str(size)}
        with provider_request("POST", f"{UPLOAD}/{container}", headers=headers, data=media, timeout=(8, 120)) as response:
            if graph_object(response).get("success") is not True:
                abort(422, "Instagram did not accept the video.")


def status(connection, revision, account, container):
    token = connection.account_token(revision, account)
    result = connection.graph_request("GET", f"{GRAPH}/{container}", token, {"fields": "status_code"})
    state = result.get("status_code")
    if state not in ("IN_PROGRESS", "FINISHED", "PUBLISHED", "ERROR", "EXPIRED"):
        abort(502, "Instagram returned an unknown Reel processing status.")
    return state


def post(connection, revision, account, container):
    token = connection.account_token(revision, account)
    result = connection.graph_request("POST", f"{GRAPH}/{account}/media_publish", token, data={"creation_id": container})
    return numeric(result.get("id"))
