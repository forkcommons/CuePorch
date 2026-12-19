"""Queue and resume an explicitly selected Library cut at an outbound destination."""

import json
import re
from threading import Event, Thread
from time import time
from uuid import UUID

from cryptography.fernet import InvalidToken
from filelock import FileLock, Timeout
from flask import abort, render_template, request
from werkzeug.exceptions import HTTPException

from browser_account_security import json_mutation, private, same_origin, secure_site
from catalog import video_version_key
import facebook_upload
import instagram_publication
import library_privacy
from library_protected_media import managed as protected_media_managed
import linkedin_live_job
import linkedin_upload
import shopify_product_media
import tumblr_publication
import tiktok_business
import team_accounts
from team_group_roles import EFFECTIVE_ROLE
import vimeo_privacy
import x_upload
import youtube_upload


SCHEMA = """
CREATE TABLE IF NOT EXISTS social_publication(
 id TEXT PRIMARY KEY, provider TEXT NOT NULL, connection TEXT NOT NULL, actor TEXT NOT NULL,
 work TEXT NOT NULL, cut TEXT NOT NULL, sha256 TEXT NOT NULL, bytes INTEGER NOT NULL, media_type TEXT NOT NULL,
 metadata TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', due INTEGER NOT NULL,
 session BLOB, offset INTEGER NOT NULL DEFAULT 0, probe INTEGER NOT NULL DEFAULT 0,
 final_sent INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
 remote TEXT, remote_privacy TEXT, error TEXT, connection_owner TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS social_publication_due ON social_publication(state,due);
CREATE INDEX IF NOT EXISTS social_publication_work ON social_publication(work,provider);
"""
MARKER = "X-CuePorch-Social"
RETRY_SECONDS = (5, 20, 60, 240)
MIME = {"mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm", "mkv": "video/x-matroska"}


def metadata_for(body, provider, pages):
    title, description = body.get("title"), body.get("description", "")
    visibility, made_for_kids = body.get("visibility"), body.get("made_for_kids")
    if provider == "tiktok":
        company = body.get("company")
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
                or any(c in title for c in "\n\r\0")
                or visibility != "private" or not isinstance(company, str) or company not in pages):
            abort(400, "Check the TikTok title, connected destination and private visibility.")
        return dict(title=title.strip(), company=company, visibility="private")
    if provider in ("linkedin", "linkedin-profile", "facebook", "instagram", "x", "tumblr"):
        page = body.get("company")
        text_limit = {"x": 280, "instagram": 2200}.get(provider, 3000)
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100 or any(c in title for c in "\n\r\0")
                or not isinstance(description, str) or len(description) > text_limit or "\0" in description
                or visibility != "public" or not isinstance(page, str) or page not in pages):
            abort(400, "Check the title, post text, connected destination and public visibility.")
        return dict(title=title.strip(), description=description, company=page, visibility=visibility)
    if provider == "shopify":
        company = body.get("company")
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
                or any(c in title for c in "\n\r\0")
                or visibility != "public" or not isinstance(company, str)
                or not shopify_product_media.PRODUCT_ID.fullmatch(company)):
            abort(400, "Check the Shopify title, product destination and public visibility.")
        return dict(title=title.strip(), company=company, visibility="public")
    category = body.get("category", "22")
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100 or any(c in title for c in "<>\n\r\0")
            or not isinstance(description, str) or len(description.encode("utf8", errors="replace")) > 5000
            or any(c in description for c in "<>\0") or visibility not in youtube_upload.PRIVACY
            or type(made_for_kids) is not bool or not isinstance(category, str) or not re.fullmatch(r"[0-9]{1,4}", category)):
        abort(400, "Check the YouTube title, description, category, visibility and audience settings.")
    return dict(snippet=dict(title=title.strip(), description=description, categoryId=category),
                status=dict(privacyStatus=visibility, selfDeclaredMadeForKids=made_for_kids))


def visibility_for(metadata):
    return metadata["visibility"] if "visibility" in metadata else metadata["status"]["privacyStatus"]


def transferable(con, work, visibility, provider):
    if work is None or work.get("asset_type", "video") != "video" or library_privacy.blocked(con, work["id"]):
        abort(404, "The selected video is unavailable.")
    if protected_media_managed(con, work["id"]):
        abort(409, "Protected videos cannot be uploaded to external providers.")
    if work["provider"] == "vimeo" and visibility != "private":
        source, _ = vimeo_privacy.target_settings(work)
        if source["visibility"] != "public" and source["visibility"] != visibility:
            abort(403, "The Vimeo source privacy restricts this video to a narrower destination audience.")
    if provider in ("tiktok", "instagram"):
        formats = ("mp4", "mov")
    elif provider == "shopify":
        formats = ("mp4", "mov", "webm")
    else:
        formats = ("mp4",) if provider in ("linkedin", "linkedin-profile", "x", "tumblr") else MIME
    limits = {"tumblr": (1, tumblr_publication.MAX_BYTES), "linkedin": (linkedin_upload.MIN_BYTES, linkedin_upload.MAX_BYTES),
              "linkedin-profile": (linkedin_upload.MIN_BYTES, linkedin_upload.MAX_BYTES),
              "facebook": (1, facebook_upload.MAX_BYTES), "x": (1, x_upload.MAX_BYTES),
              "tiktok": (1, tiktok_business.MAX_BYTES), "instagram": (1, instagram_publication.MAX_BYTES),
              "shopify": (1, 1000**3)}
    minimum, maximum = limits.get(provider, (1, 256 * 1000**3))
    for role in ("original", "playback"):
        for file in work["files"]:
            if (file["role"] == role and file["format"] in formats and minimum <= file["bytes"] <= maximum
                    and re.fullmatch(r"[0-9a-f]{64}", file["sha256"])):
                return file
    if provider in ("linkedin", "linkedin-profile"):
        abort(409, "LinkedIn needs a retained MP4 between 75 KB and 500 MB.")
    if provider == "facebook":
        abort(409, "Facebook needs a retained video under 4 GB.")
    if provider == "x":
        abort(409, "X needs a retained MP4 up to 512 MiB.")
    if provider == "tiktok":
        abort(409, f"TikTok needs a retained MP4 or MOV up to {tiktok_business.MAX_BYTES} bytes.")
    if provider == "instagram":
        abort(409, "Instagram needs a retained MP4 or MOV up to 1 GB.")
    if provider == "shopify":
        abort(409, "Shopify needs a retained MP4, MOV or WebM up to 1 GB.")
    abort(409, "This version needs a retained video file before it can be published.")


def migrate(con):
    columns = {row[1] for row in con.execute("PRAGMA table_info(social_publication)")}
    if "connection_owner" not in columns:
        con.execute("ALTER TABLE social_publication ADD COLUMN connection_owner TEXT NOT NULL DEFAULT ''")


def disconnect(con, provider, owner=""):
    con.execute("""UPDATE action SET status='canceled',decision='disconnect' WHERE status IN ('waiting','eligible')
                   AND id IN (SELECT id FROM social_publication WHERE connection_owner=? AND state='queued'
                   AND (? IS NULL OR provider=?))""", (owner, provider, provider))
    con.execute("""UPDATE social_publication SET state=CASE WHEN final_sent THEN 'unconfirmed' ELSE 'canceled' END,
                   session=NULL,error=?
                   WHERE connection_owner=? AND state='queued' AND (? IS NULL OR provider=?)""",
                ("The destination account disconnected. Check its channel for any transfer already accepted.",
                 owner, provider, provider))


def remove_member(con, uid):
    suffix = ":" + uid
    for table in ("workspace_integration_attempt", "workspace_integration_connection"):
        con.execute(f"DELETE FROM {table} WHERE substr(provider, -length(?))=?", (suffix, suffix))
    disconnect(con, None, uid)


class AwaitingApproval(Exception):
    pass


class Publisher:
    def __init__(self, app, tx, database, root, connection, find_work, sharing_access, can_edit):
        self.app, self.tx, self.root = app, tx, root
        self.connection, self.find_work, self.sharing_access = connection, find_work, sharing_access
        self.can_edit = can_edit
        self.provider = connection.config.key
        self.stop = Event()
        self.lock = FileLock(str(database.with_suffix(f".{self.provider}-publish.lock")), timeout=0)
        self.worker = None
        if connection.configured:
            self.worker = Thread(target=self.run, name=f"CuePorch {connection.config.name} publication", daemon=True)
            self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(10)

    def grant(self, job):
        return self.connection.for_member(job["connection_owner"])

    def authorize(self, con, job):
        connection = self.grant(job)
        connection.authorize(con, job["connection"])
        if not con.execute("SELECT 1 FROM social_publication WHERE id=? AND state='queued'", (job["id"],)).fetchone():
            abort(409, "The upload was canceled.")
        if not con.execute("SELECT 1 FROM action WHERE id=? AND status='eligible'", (job["id"],)).fetchone():
            raise AwaitingApproval
        if self.stop.is_set():
            abort(503, "CuePorch is stopping the upload worker.")
        metadata = json.loads(job["metadata"])
        visibility = visibility_for(metadata)
        actor = job["actor"]
        if connection.owner and actor != "team:" + connection.owner:
            abort(403, "The upload is limited to its original member connection.")
        if actor.startswith("team:"):
            row = team_accounts.active_member(
                con, actor[5:], columns=f"m.id,{EFFECTIVE_ROLE} AS role")
            if not row or not team_accounts.member_can(con, row, "publish", work_id=job["work"]):
                abort(403, "The team member who queued this upload no longer has access.")
            rules = self.sharing_access(con, row, work=job["work"])
            if not rules["outbound"] or visibility not in rules["modes"]:
                abort(403, "The current workspace sharing policy prevents this upload.")
        work = self.find_work(job["work"])
        file = transferable(con, work, visibility, self.provider)
        if job["cut"] != video_version_key(work) or job["sha256"] != file["sha256"]:
            abort(409, "The video changed while this upload was queued. Select its current cut to publish.")
        return metadata

    def media_part(self, job, offset, count):
        source = self.root / "objects" / job["sha256"]
        try:
            with source.open("rb") as media:
                media.seek(offset)
                body = media.read(count)
        except OSError:
            abort(409, "The retained video file is unavailable.")
        if len(body) != count:
            abort(409, "The retained video file no longer matches its recorded size.")
        return body

    def save_session(self, job, session, offset, delay=0):
        with self.tx() as con:
            con.execute("""UPDATE social_publication SET session=?,offset=?,attempts=0,error=NULL,due=?
                           WHERE id=? AND state='queued'""",
                        (self.grant(job).cipher.encrypt(json.dumps(session).encode()), offset,
                         int(time()) + delay, job["id"]))

    def saved_session(self, job):
        try:
            return json.loads(self.grant(job).cipher.decrypt(job["session"]))
        except (InvalidToken, ValueError):
            abort(409, "The video upload session could not be reopened.")

    def unconfirmed(self, job, destination):
        with self.tx() as con:
            con.execute("""UPDATE social_publication SET state='unconfirmed',session=NULL,error=?
                           WHERE id=? AND state='queued'""",
                        (f"The provider may have published the video. Check {destination} before sending another.",
                         job["id"]))

    def finalize_public_post(self, job, send, destination, visibility="public"):
        with self.tx() as con:
            self.authorize(con, job)
            con.execute("UPDATE social_publication SET final_sent=1 WHERE id=?", (job["id"],))
        try:
            post_id = send()
        except HTTPException as error:
            if error.code >= 500:
                self.unconfirmed(job, destination)
                return
            with self.tx() as con:
                con.execute("UPDATE social_publication SET final_sent=0 WHERE id=? AND state='queued'", (job["id"],))
                if error.code == 429:
                    con.execute("""UPDATE action SET status='waiting',decision=NULL WHERE id=? AND decision='automatic'
                                   AND EXISTS(SELECT 1 FROM policy WHERE step='publication' AND required=1)""",
                                (job["id"],))
            raise
        with self.tx() as con:
            self.authorize(con, job)
            con.execute("""UPDATE social_publication SET state='delivered',session=NULL,remote=?,
                           remote_privacy=?,error=NULL,offset=bytes WHERE id=? AND state IN ('queued','unconfirmed')""",
                        (post_id, visibility, job["id"]))

    def tick(self):
        with self.tx() as con:
            job = con.execute("""SELECT p.* FROM social_publication p JOIN action a ON a.id=p.id
                                 WHERE p.provider=? AND p.state='queued' AND a.status='eligible' AND p.due<=?
                                 ORDER BY p.due,p.rowid LIMIT 1""", (self.provider, int(time()))).fetchone()
        if not job:
            return False
        try:
            self.post_next(job)
        except AwaitingApproval:
            return False
        except HTTPException as error:
            if self.stop.is_set():
                return False
            attempts = job["attempts"] + 1
            retry = (error.code == 429 or error.code >= 500) and attempts <= len(RETRY_SECONDS)
            wait = max(RETRY_SECONDS[attempts - 1], int(getattr(error, "retry_after", 0) or 0)) if retry else 0
            with self.tx() as con:
                con.execute("""UPDATE social_publication SET state=?,due=?,attempts=?,error=?,
                               session=CASE WHEN ? THEN session ELSE NULL END WHERE id=? AND state='queued'""",
                            ("queued" if retry else "failed", int(time()) + wait, attempts,
                             error.description, retry, job["id"]))
        return True

    def run(self):
        while not self.stop.is_set():
            try:
                with self.lock, self.app.app_context():
                    if self.tick():
                        continue
            except Timeout:
                pass
            except Exception:
                self.app.logger.exception("Social publication failed to process a queued upload.")
            self.stop.wait(1)


class YoutubePublisher(Publisher):

    def post_next(self, job):
        with self.tx() as con:
            metadata = self.authorize(con, job)
        connection = self.grant(job)
        args = (connection, job["connection"])
        media_type, size = job["media_type"], job["bytes"]
        if not job["session"]:
            address = youtube_upload.start(*args, metadata, media_type, size)
            with self.tx() as con:
                self.authorize(con, job)
                con.execute("UPDATE social_publication SET session=?,attempts=0,error=NULL WHERE id=?",
                            (connection.cipher.encrypt(address.encode("ascii")), job["id"]))
            return
        try:
            address = connection.cipher.decrypt(job["session"]).decode("ascii")
        except (InvalidToken, UnicodeError):
            abort(409, "The saved upload session cannot be opened. Reconnect the YouTube account.")
        body = b""
        offset = job["offset"]
        if not job["probe"] and offset < size:
            body = self.media_part(job, offset, min(youtube_upload.CHUNK, size - offset))
            with self.tx() as con:
                self.authorize(con, job)
                con.execute("UPDATE social_publication SET probe=1,final_sent=max(final_sent,?) WHERE id=?",
                            (offset + len(body) == size, job["id"]))
        result = youtube_upload.transfer(*args, address, media_type, size, offset, body)
        with self.tx() as con:
            if "id" in result:
                self.authorize(con, job)
                warning = None if result["privacy"] == metadata["status"]["privacyStatus"] else (
                    "YouTube did not confirm the requested privacy. Check the video in its channel."
                )
                con.execute("""UPDATE social_publication SET state='delivered',session=NULL,offset=bytes,
                               remote=?,remote_privacy=?,error=? WHERE id=? AND state IN ('queued','unconfirmed')""",
                            (result["id"], result["privacy"], warning, job["id"]))
            elif result.get("expired"):
                if job["final_sent"] or (body and offset + len(body) == size):
                    abort(409, "The upload session expired after a final request. Check the channel before publishing again.")
                con.execute("""UPDATE social_publication SET session=NULL,offset=0,probe=0,attempts=0,error=NULL
                               WHERE id=? AND state='queued'""", (job["id"],))
            else:
                acknowledged = result["offset"]
                if acknowledged == size:
                    abort(502, "YouTube received all bytes and has yet to confirm the video ID.")
                if body and acknowledged < offset + len(body):
                    con.execute("UPDATE social_publication SET offset=?,probe=1,due=? WHERE id=? AND state='queued'",
                                (acknowledged, int(time()) + max(1, result["delay"]), job["id"]))
                else:
                    con.execute("""UPDATE social_publication SET offset=?,probe=0,attempts=0,error=NULL,due=?
                                   WHERE id=? AND state='queued'""",
                                (acknowledged, int(time()) + result["delay"], job["id"]))

class LinkedinPublisher(Publisher):
    DESTINATION = "the LinkedIn Company Page"
    LABEL = "LinkedIn Company Page"
    CHECK = "Company Page"

    def owner_urn(self, metadata):
        return "urn:li:organization:" + metadata["company"]

    def validate_destination(self, con, metadata, connection=None):
        if metadata["company"] != (connection or self.connection).company:
            abort(409, f"The {self.LABEL} changed. Open a new publication request.")

    def post_next(self, job):
        if job["final_sent"]:
            self.unconfirmed(job, self.DESTINATION)
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
            self.validate_destination(con, metadata, self.grant(job))
        owner = self.owner_urn(metadata)
        args = (self.grant(job), job["connection"])
        if not job["session"]:
            session = linkedin_upload.start_for(*args, owner, job["bytes"])
            session["started"] = int(time())
            self.save_session(job, session, 0)
            return
        session = self.saved_session(job)
        index = len(session["tags"])
        if index < len(session["parts"]):
            if time() * 1000 >= session["expires"]:
                abort(409, "LinkedIn's video upload addresses expired. Open a new publication request.")
            first, last, address = session["parts"][index]
            data = self.media_part(job, first, last - first + 1)
            with self.tx() as con:
                self.authorize(con, job)
                con.execute("UPDATE social_publication SET probe=1 WHERE id=?", (job["id"],))
            session["tags"].append(linkedin_upload.send_part(session, address, data))
            self.save_session(job, session, last + 1)
            return
        state = linkedin_upload.status_for(*args, session, owner, self.LABEL)
        if state == "AVAILABLE":
            self.finalize_public_post(job, lambda: linkedin_upload.post_for(*args, session["video"], owner, metadata),
                                      self.DESTINATION)
            return
        if time() - session["started"] > 2 * 3600:
            abort(409, f"LinkedIn is still processing the video. Check the {self.CHECK} before publishing again.")
        if state == "WAITING_UPLOAD" and not session["finalized"]:
            with self.tx() as con:
                self.authorize(con, job)
            linkedin_upload.finalize(*args, session)
            session["finalized"] = True
        self.save_session(job, session, job["bytes"], linkedin_upload.POLL_SECONDS)


class LinkedinProfilePublisher(LinkedinPublisher):
    DESTINATION = "the LinkedIn Profile"
    LABEL = "LinkedIn Profile"
    CHECK = "Profile"

    def owner_urn(self, metadata):
        return "urn:li:person:" + metadata["company"]

    def validate_destination(self, con, metadata, connection=None):
        if metadata["company"] not in (connection or self.connection).pages(con):
            abort(409, f"The {self.LABEL} changed. Open a new publication request.")


class FacebookPublisher(Publisher):
    def post_next(self, job):
        if job["final_sent"]:
            self.unconfirmed(job, "the Facebook Page")
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
        args = self.grant(job), job["connection"], metadata["company"]
        size, offset = job["bytes"], job["offset"]
        if not job["session"]:
            self.save_session(job, facebook_upload.start(*args, size), 0)
            return
        session = self.saved_session(job)
        if offset == size:
            self.finalize_public_post(job, lambda: facebook_upload.post(*args, session, metadata), "the Facebook Page")
            return
        body = self.media_part(job, offset, session["end"] - offset)
        with self.tx() as con:
            self.authorize(con, job)
            con.execute("UPDATE social_publication SET probe=1 WHERE id=?", (job["id"],))
        acknowledged, end = facebook_upload.send_part(*args, session, size, offset, body)
        session["end"] = end
        self.save_session(job, session, acknowledged)


class InstagramPublisher(Publisher):
    DESTINATION = "the selected Instagram account"

    def post_next(self, job):
        if job["final_sent"]:
            self.unconfirmed(job, self.DESTINATION)
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
        args = self.grant(job), job["connection"], metadata["company"]
        size = job["bytes"]
        if not job["session"]:
            container = instagram_publication.start(*args, metadata["description"] or metadata["title"])
            self.save_session(job, {"container": container, "polls": 0}, 0)
            return

        session = self.saved_session(job)
        container = session["container"]
        if job["offset"] < size:
            def before_send():
                with self.tx() as con:
                    self.authorize(con, job)

            path = self.root / "objects" / job["sha256"]
            instagram_publication.upload(*args, container, path, size, job["sha256"], before_send)
            self.save_session(job, session, size)
            return

        state = instagram_publication.status(*args, container)
        if state == "FINISHED":
            self.finalize_public_post(job, lambda: instagram_publication.post(*args, container), self.DESTINATION)
        elif state == "PUBLISHED":
            self.unconfirmed(job, self.DESTINATION)
        elif state in ("ERROR", "EXPIRED"):
            abort(422, "Instagram could not finish processing this Reel.")
        elif session["polls"] + 1 >= instagram_publication.MAX_POLLS:
            abort(409, "Instagram did not finish processing this Reel within five checks.")
        else:
            session["polls"] += 1
            self.save_session(job, session, size, instagram_publication.POLL_SECONDS)


class XPublisher(Publisher):
    def post_next(self, job):
        if job["final_sent"]:
            self.unconfirmed(job, "the X account")
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
        args = self.grant(job), job["connection"]
        size, offset = job["bytes"], job["offset"]
        owner = metadata["company"]
        if not job["session"]:
            x_upload.account(*args, owner)
            self.save_session(job, x_upload.start(*args, size), 0)
            return
        session = self.saved_session(job)
        if time() >= session["expires"]:
            abort(409, "X's video upload expired. Open a new publication request.")
        if offset < size:
            body = self.media_part(job, offset, min(x_upload.CHUNK, size - offset))
            with self.tx() as con:
                self.authorize(con, job)
                con.execute("UPDATE social_publication SET probe=1 WHERE id=?", (job["id"],))
            x_upload.send_part(*args, session, body)
            session["segment"] += 1
            self.save_session(job, session, offset + len(body))
            return
        delay = x_upload.processing(*args, session)
        if delay:
            session["finalized"] = True
            self.save_session(job, session, offset, delay)
            return
        x_upload.account(*args, owner)
        self.finalize_public_post(job, lambda: x_upload.post(*args, session, metadata["description"]), "the X account")


class TikTokPublisher(Publisher):
    def post_next(self, job):
        destination = "the selected TikTok Ads Manager Asset Library"
        if job["final_sent"]:
            self.unconfirmed(job, destination)
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
        source = self.root / "objects" / job["sha256"]
        send = lambda: tiktok_business.upload(
            self.grant(job), job["connection"], metadata["company"], metadata["title"],
            source, job["bytes"], job["sha256"], job["media_type"])
        self.finalize_public_post(job, send, destination, visibility="private")

class TumblrPublisher(Publisher):
    def post_next(self, job):
        if job["final_sent"]:
            self.unconfirmed(job, "the selected Tumblr blog")
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
        self.finalize_public_post(job, lambda: tumblr_publication.post(
            self.grant(job), job["connection"], metadata, self.root / "objects" / job["sha256"],
            job["bytes"], job["sha256"]), "the selected Tumblr blog")


class ShopifyPublisher(Publisher):
    DESTINATION = "Shopify Files and the selected product"

    def post_next(self, job):
        if job["final_sent"]:
            self.unconfirmed(job, self.DESTINATION)
            return
        with self.tx() as con:
            metadata = self.authorize(con, job)
        grant = self.grant(job)
        revision = job["connection"]
        product_id = metadata["company"]
        size = job["bytes"]

        if not job["session"]:
            shopify_product_media.product(grant, revision, product_id)
            source = self.root / "objects" / job["sha256"]
            url = shopify_product_media.stage_media(
                grant, revision, source, size, job["sha256"], job["media_type"]
            )
            self.save_session(job, {"resource": url}, size)
            return

        session = self.saved_session(job)
        if "video" not in session:
            with self.tx() as con:
                self.authorize(con, job)
                con.execute("UPDATE social_publication SET final_sent=1 WHERE id=?", (job["id"],))
            try:
                video_id, _ = shopify_product_media.create_video(
                    grant, revision, session["resource"], metadata["title"]
                )
            except HTTPException as error:
                if error.code >= 500:
                    self.unconfirmed(job, self.DESTINATION)
                    return
                with self.tx() as con:
                    con.execute("UPDATE social_publication SET final_sent=0 WHERE id=? AND state='queued'",
                                (job["id"],))
                    if error.code == 429:
                        con.execute("""UPDATE action SET status='waiting',decision=NULL
                                       WHERE id=? AND decision='automatic'
                                       AND EXISTS(SELECT 1 FROM policy WHERE step='publication' AND required=1)""",
                                    (job["id"],))
                raise
            with self.tx() as con:
                con.execute("""UPDATE social_publication SET session=?,final_sent=0,attempts=0,error=NULL
                               WHERE id=? AND state='queued'""",
                            (grant.cipher.encrypt(json.dumps({"video": video_id, "started": int(time())}).encode()),
                             job["id"]))
            return

        video_id = session["video"]
        started = session["started"]
        status = shopify_product_media.file_status(grant, revision, video_id)
        if status == "FAILED":
            abort(422, "Shopify could not process the video file. Check Shopify Files before publishing again.")
        if status == "READY":
            self.finalize_public_post(
                job,
                lambda: shopify_product_media.attach_product(grant, revision, video_id, product_id),
                self.DESTINATION
            )
            return
        if time() - started > 15 * 60:
            abort(409, "Shopify is still processing the video. Check Shopify Files before publishing again.")
        self.save_session(job, session, size, 3)
        return

def register(app, tx, database, root, origin, connections, read_works, title_for, operator_name,
             team_member, authorize_editor, can_edit, action, sharing_access, enforce_sharing):
    def find_work(uid):
        return next((work for work in read_works() if work["id"] == uid), None)

    workers = [cls(app, tx, database, root, connections[provider], find_work, sharing_access, can_edit)
               for provider, cls in (("youtube", YoutubePublisher), ("linkedin", LinkedinPublisher),
                                     ("linkedin-profile", LinkedinProfilePublisher),
                                     ("facebook", FacebookPublisher), ("instagram", InstagramPublisher),
                                     ("x", XPublisher), ("tiktok", TikTokPublisher),
                                     ("shopify", ShopifyPublisher), ("tumblr", TumblrPublisher))]

    def close():
        for worker in workers:
            worker.close()

    app.extensions["stop_social_publication"] = close

    def destination(provider):
        connection = connections.get(provider)
        if connection is None:
            abort(404)
        return connection

    def pages_for(con, connection):
        if connection.config.key in ("facebook", "instagram", "linkedin-profile", "tiktok", "x", "tumblr"):
            return {page: row["name"] for page, row in connection.pages(con).items()}
        if connection.config.key == "linkedin" and connection.company:
            return {connection.company: connection.company}
        return {}

    def identity(con, uid):
        actor = operator_name(con)
        if actor:
            return actor, None
        authorize_editor(con, uid, capability="publish")
        actor = team_accounts.actor_id(team_member(con))
        return actor, actor

    def selected_connection(con, provider, actor):
        connection = destination(provider)
        if provider != "shopify" and actor.startswith("team:"):
            personal = connection.for_member(actor[5:])
            if personal.connection(con):
                return personal
        return connection

    @app.get("/operator/videos/<uuid:work>/social")
    def social_page(work):
        secure_site(origin)
        provider = request.args.get("destination", "youtube")
        connection = destination(provider)
        return private(render_template("social_publication.html", work=str(work), provider=provider,
                                       provider_name=connection.config.name, team=request.args.get("team") == "1"))

    def receipt(con, uid, work, connection, own_jobs):
        provider = connection.config.key
        entries = con.execute("""SELECT p.id,p.state,p.offset,p.bytes,p.metadata,p.remote,p.remote_privacy,p.error,p.final_sent,
                                  a.status AS approval FROM social_publication p JOIN action a ON a.id=p.id
                                  WHERE p.work=? AND p.provider=? AND (? IS NULL OR p.actor=?)
                                  ORDER BY p.rowid DESC LIMIT 20""", (uid, provider, own_jobs, own_jobs)).fetchall()
        jobs = []
        for job in entries:
            metadata = json.loads(job["metadata"])
            state = job["state"]
            if state == "queued" and job["approval"] in ("waiting", "rejected"):
                state = "waiting for publication approval" if job["approval"] == "waiting" else "rejected"
            remote = job["remote"]
            link = None
            if remote:
                if provider in ("linkedin", "linkedin-profile"):
                    link = linkedin_upload.link(remote)
                elif provider == "facebook":
                    link = facebook_upload.link(metadata["company"], remote)
                elif provider == "tumblr":
                    link = f"https://www.tumblr.com/{metadata['company']}/{remote}"
                elif provider == "x":
                    link = x_upload.link(remote)
                elif provider == "tiktok":
                    link = "https://ads.tiktok.com/"
                elif provider == "shopify":
                    link = f"https://{shopify_product_media.shop_domain(metadata['shop'])}/admin/products/{metadata['company'].rsplit('/', 1)[-1]}"
                elif provider == "youtube":
                    link = f"https://www.youtube.com/watch?v={remote}"
            jobs.append(dict(id=job["id"], state=state, sent=job["offset"], bytes=job["bytes"], company=metadata.get("company"),
                             cancelable=job["state"] == "queued" and not job["final_sent"],
                             requested_privacy=visibility_for(metadata),
                             privacy=job["remote_privacy"], error=job["error"], link=link,
                             remote_id=remote if provider in ("instagram", "tiktok", "shopify") else None))
        policy = sharing_access(con, work=uid)
        modes = [mode for mode in youtube_upload.PRIVACY if mode in policy["modes"]]
        if provider == "youtube":
            allowed = policy["outbound"] and bool(modes)
        elif provider == "tiktok":
            allowed = policy["outbound"] and "private" in modes
        else:
            allowed = policy["outbound"] and "public" in modes
        pages = pages_for(con, connection) if allowed else {}
        grant = connection.connection(con)
        return dict(cut=video_version_key(work), title=title_for(con, work)[:100],
                    configured=connection.configured, connected=bool(grant), jobs=jobs,
                    allowed=allowed, modes=modes, connection_scope="personal" if connection.owner else "workspace",
                    connection_revision=grant["revision"] if grant else None,
                    shop=connection.store_for(con) if provider == "shopify" and grant else "",
                    company=next(iter(pages), None) if provider in ("linkedin", "linkedin-profile", "x") else None,
                    pages=[dict(id=page, name=name) for page, name in pages.items()])

    @app.get("/api/library/work/<uuid:work>/social/shopify/products")
    def shopify_products(work):
        secure = secure_site(origin)
        same_origin(secure)
        uid = str(work)
        with tx() as con:
            identity(con, uid)
            connection = destination("shopify")
            item = find_work(uid)
            if item is None or item.get("asset_type", "video") != "video" or library_privacy.blocked(con, uid):
                abort(404, "The selected video is unavailable.")
            enforce_sharing(con, feature="outbound", settings=library_privacy.DEFAULTS | {"visibility": "public"},
                            work=uid)
            connection.require_configured()
            revision = connection.authorize(con, request.args.get("revision"))["revision"]
        result = shopify_product_media.products(connection, revision, request.args.get("q", ""), request.args.get("cursor"))
        return private(result)

    @app.route("/api/library/work/<uuid:work>/social/<provider>", methods=("GET", "POST"))
    def publication(work, provider):
        secure = secure_site(origin)
        same_origin(secure)
        body = json_mutation(secure, MARKER) if request.method == "POST" else None
        uid = str(work)
        with tx() as con:
            actor, own_jobs = identity(con, uid)
            connection = selected_connection(con, provider, actor)
            item = find_work(uid)
            if item is None or item.get("asset_type", "video") != "video" or library_privacy.blocked(con, uid):
                abort(404, "The selected video is unavailable.")
            if body is None:
                return private(receipt(con, uid, item, connection, own_jobs))
            if protected_media_managed(con, uid):
                abort(409, "Protected videos cannot be uploaded to external providers.")
            scope = "personal" if connection.owner else "workspace"
            if body.get("connection_scope", "workspace") != scope:
                abort(409, "The publishing account changed. Reopen this video to confirm the destination.")
            metadata = metadata_for(body, provider, pages_for(con, connection))
            visibility = visibility_for(metadata)
            enforce_sharing(con, feature="outbound", settings=library_privacy.DEFAULTS | {"visibility": visibility},
                            work=uid)
            connection.require_configured()
            grant = connection.connection(con)
            if not grant:
                abort(409, "Connect this provider to continue.")
            revision = grant["revision"]
            if provider == "shopify":
                if body.get("connection_revision") != revision:
                    abort(409, "The publishing account changed. Reopen this video to confirm the destination.")
            elif "connection_revision" in body and body["connection_revision"] != revision:
                abort(409, "The publishing account changed. Reopen this video to confirm the destination.")
            if provider == "shopify":
                metadata["shop"] = connection.store_for(con)
            file = transferable(con, item, visibility, provider)
            cut = video_version_key(item)
            if cut != body.get("cut"):
                abort(409, "The current cut changed. Reload the video before publishing.")
            try:
                request_id = provider + "-" + UUID(str(body.get("id"))).hex
            except ValueError:
                abort(400, "Open a new request before sending this video.")
            encoded = json.dumps(metadata, sort_keys=True)
            prior = con.execute("""SELECT work,actor,cut,metadata,connection_owner FROM social_publication
                                  WHERE id=?""", (request_id,)).fetchone()
            if prior:
                if tuple(prior) != (uid, actor, cut, encoded, connection.owner):
                    abort(409, "This publication request has already been used.")
            else:
                action(con, request_id, "publication", dict(work=uid, destination=connection.config.name,
                                                            company=metadata.get("company"), visibility=visibility, cut=cut))
                con.execute("""INSERT INTO social_publication(id,provider,connection,actor,work,cut,sha256,
                               bytes,media_type,metadata,due,connection_owner) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (request_id, provider, revision, actor, uid, cut, file["sha256"], file["bytes"],
                             MIME[file["format"]], encoded, int(time()), connection.owner))
            return private(receipt(con, uid, item, connection, own_jobs), 200 if prior else 202)

    def archive_payload(con, uid, opens, provider, connection, source, work_uid, item,
                        job_id=None, company=None):
        if item is not None:
            data = receipt(con, work_uid, item, connection, None)
        else:
            grant = connection.connection(con)
            policy = sharing_access(con, work=work_uid)
            modes = [mode for mode in youtube_upload.PRIVACY if mode in policy["modes"]]
            allowed = policy["outbound"] and "public" in modes
            pages = pages_for(con, connection) if allowed else {}
            data = dict(cut=None, title="", configured=connection.configured, connected=bool(grant), jobs=[],
                        allowed=allowed, modes=modes, connection_scope="personal" if connection.owner else "workspace",
                        connection_revision=grant["revision"] if grant else None, shop="",
                        company=next(iter(pages), None),
                        pages=[dict(id=page, name=name) for page, name in pages.items()])
        archive = None
        if work_uid is not None:
            if job_id is not None:
                row = con.execute("""SELECT p.id,p.work,p.state,p.remote,p.error,p.metadata,a.status AS approval
                    FROM linkedin_live_archive l JOIN social_publication p ON p.id=l.job
                    JOIN action a ON a.id=p.id
                    WHERE l.job=? AND l.event=? AND l.opens=? AND l.provider=? AND l.work=?""",
                    (job_id, uid, opens, provider, work_uid)).fetchone()
            elif company is not None:
                row = con.execute("""SELECT p.id,p.work,p.state,p.remote,p.error,p.metadata,a.status AS approval
                    FROM linkedin_live_archive l JOIN social_publication p ON p.id=l.job
                    JOIN action a ON a.id=p.id
                    WHERE l.event=? AND l.opens=? AND l.provider=? AND l.company=? AND l.work=?
                    ORDER BY p.rowid DESC LIMIT 1""", (uid, opens, provider, company, work_uid)).fetchone()
            else:
                row = con.execute("""SELECT p.id,p.work,p.state,p.remote,p.error,p.metadata,a.status AS approval
                    FROM linkedin_live_archive l JOIN social_publication p ON p.id=l.job
                    JOIN action a ON a.id=p.id
                    WHERE l.event=? AND l.opens=? AND l.provider=? AND l.work=?
                    ORDER BY p.rowid DESC LIMIT 1""", (uid, opens, provider, work_uid)).fetchone()
            if row:
                state = row["state"]
                if state == "queued" and row["approval"] in ("waiting", "rejected"):
                    state = "waiting for publication approval" if row["approval"] == "waiting" else "rejected"
                remote = row["remote"]
                link = linkedin_upload.link(remote) if remote and linkedin_upload.POST.fullmatch(remote) else None
                try:
                    stored = json.loads(row["metadata"])
                except (TypeError, ValueError):
                    stored = {}
                archive = dict(id=row["id"], work=row["work"], state=state,
                               company=stored.get("company") if isinstance(stored, dict) else None,
                               remote=remote, error=row["error"], approval=row["approval"], link=link)
        data.update(provider=provider, provider_name=connection.config.name, event=uid, opens=opens,
                    completed=source["completed"], work=work_uid,
                    recording=dict(state=source["state"], work=source["work"], source=source["source"],
                                   error=source["error"]),
                    archive=archive)
        return data

    @app.route("/api/live-events/<uid>/<int:opens>/destinations/linkedin/archive", methods=("GET", "POST"),
               defaults={"provider": "linkedin"})
    @app.route("/api/live-events/<uid>/<int:opens>/destinations/linkedin-member/archive", methods=("GET", "POST"),
               defaults={"provider": "linkedin-profile"})
    def live_archive(uid, opens, provider):
        secure = secure_site(origin)
        same_origin(secure)
        body = json_mutation(secure, MARKER) if request.method == "POST" else None
        with tx() as con:
            actor = operator_name(con)
            if not actor:
                abort(403)
            connection = selected_connection(con, provider, actor)
            source = linkedin_live_job.archive_source(con, uid, opens)
            if body is None:
                requested = request.args.get("work")
                if requested:
                    try:
                        work_uid = str(UUID(requested))
                    except (ValueError, TypeError):
                        abort(404, "The selected video is unavailable.")
                    item = find_work(work_uid)
                    if item is None or item.get("asset_type", "video") != "video" or library_privacy.blocked(con, work_uid):
                        abort(404, "The selected video is unavailable.")
                else:
                    work_uid, item = source["work"], find_work(source["work"]) if source["work"] else None
                requested_company = request.args.get("company") or None
                return private(archive_payload(con, uid, opens, provider, connection, source, work_uid, item,
                                               company=requested_company))
            if not source["completed"]:
                abort(409, "The LinkedIn Live occurrence has not finished yet.")
            if body.get("work") is not None:
                try:
                    work_uid = str(UUID(str(body["work"])))
                except (ValueError, TypeError):
                    abort(400, "Choose a retained Library cut for this occurrence.")
            else:
                work_uid = source["work"]
            if not work_uid:
                abort(409, source["error"] or "No retained Library cut is available for this occurrence yet.")
            item = find_work(work_uid)
            if item is None or item.get("asset_type", "video") != "video" or library_privacy.blocked(con, work_uid):
                abort(404, "The selected video is unavailable.")
            if protected_media_managed(con, work_uid):
                abort(409, "Protected videos cannot be uploaded to external providers.")
            scope = "personal" if connection.owner else "workspace"
            if body.get("connection_scope", "workspace") != scope:
                abort(409, "The publishing account changed. Reopen this video to confirm the destination.")
            pages = pages_for(con, connection)
            if not pages:
                abort(409, "Connect a LinkedIn destination before archiving this occurrence.")
            company = body.get("company")
            if company is None and len(pages) == 1:
                company = next(iter(pages))
            if company is None:
                abort(400, "Choose a LinkedIn destination for this archive publication.")
            default_title = " ".join(str(title_for(con, item) or source.get("title") or "LinkedIn Live replay").split())
            default_title = default_title[:100].strip() or "LinkedIn Live replay"
            meta_body = dict(
                company=company,
                title=body.get("title") if body.get("title") is not None else default_title,
                description=body.get("description", ""),
                visibility=body.get("visibility", "public"),
            )
            metadata = metadata_for(meta_body, provider, pages)
            visibility = visibility_for(metadata)
            enforce_sharing(con, feature="outbound", settings=library_privacy.DEFAULTS | {"visibility": visibility},
                            work=work_uid)
            connection.require_configured()
            grant = connection.connection(con)
            if not grant:
                abort(409, "Connect this provider to continue.")
            revision = grant["revision"]
            if "connection_revision" in body and body["connection_revision"] != revision:
                abort(409, "The publishing account changed. Reopen this video to confirm the destination.")
            file = transferable(con, item, visibility, provider)
            cut = video_version_key(item)
            if cut != body.get("cut"):
                abort(409, "The current cut changed. Reload the video before publishing.")
            try:
                request_id = provider + "-" + UUID(str(body.get("id"))).hex
            except (ValueError, TypeError):
                abort(400, "Open a new request before sending this video.")
            encoded = json.dumps(metadata, sort_keys=True)
            prior = con.execute("""SELECT work,actor,cut,metadata,connection_owner FROM social_publication
                                   WHERE id=?""", (request_id,)).fetchone()
            if prior:
                linked = con.execute("SELECT event,opens,provider,work FROM linkedin_live_archive WHERE job=?",
                                     (request_id,)).fetchone()
                if (not linked or tuple(linked) != (uid, opens, provider, work_uid)
                        or tuple(prior) != (work_uid, actor, cut, encoded, connection.owner)):
                    abort(409, "This publication request has already been used.")
            else:
                existing = con.execute("""SELECT l.job,p.state,a.status AS approval FROM linkedin_live_archive l
                    JOIN social_publication p ON p.id=l.job JOIN action a ON a.id=p.id
                    WHERE l.event=? AND l.opens=? AND l.provider=? AND l.company=? AND l.work=?
                    ORDER BY p.rowid DESC LIMIT 1""",
                    (uid, opens, provider, metadata["company"], work_uid)).fetchone()
                if existing and existing["state"] in ("queued", "delivered", "unconfirmed") and not (
                        existing["state"] == "queued" and existing["approval"] == "rejected"):
                    return private(archive_payload(con, uid, opens, provider, connection, source, work_uid, item,
                                                   job_id=existing["job"]))
                if existing:
                    con.execute("DELETE FROM linkedin_live_archive WHERE job=?", (existing["job"],))
                action(con, request_id, "publication", dict(
                    work=work_uid, destination=connection.config.name, company=metadata.get("company"),
                    visibility=visibility, cut=cut))
                con.execute("""INSERT INTO social_publication(id,provider,connection,actor,work,cut,sha256,
                               bytes,media_type,metadata,due,connection_owner) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (request_id, provider, revision, actor, work_uid, cut, file["sha256"], file["bytes"],
                             MIME[file["format"]], encoded, int(time()), connection.owner))
                con.execute("INSERT INTO linkedin_live_archive VALUES(?,?,?,?,?,?,?,?)",
                            (request_id, uid, opens, provider, metadata["company"], work_uid, actor, int(time())))
            return private(archive_payload(con, uid, opens, provider, connection, source, work_uid, item,
                                           job_id=request_id),
                           200 if prior else 202)

    @app.post("/api/library/work/<uuid:work>/social/<provider>/<job>/cancel")
    def cancel_upload(work, provider, job):
        secure = secure_site(origin)
        json_mutation(secure, MARKER)
        uid = str(work)
        with tx() as con:
            actor, own_jobs = identity(con, uid)
            connection = selected_connection(con, provider, actor)
            item = find_work(uid)
            if item is None or library_privacy.blocked(con, uid):
                abort(404, "The selected video is unavailable.")
            canceled = con.execute("""UPDATE social_publication SET state='canceled',session=NULL,error=NULL
                                       WHERE id=? AND work=? AND provider=? AND state='queued' AND final_sent=0
                                       AND (? IS NULL OR actor=?)""", (job, uid, provider, own_jobs, own_jobs)).rowcount
            if not canceled:
                abort(409, "The upload can no longer be canceled. Check its current status.")
            con.execute("""UPDATE action SET status='canceled',decision='cancel',actor=?
                           WHERE id=? AND status IN ('waiting','eligible')""", (actor, job))
            return private(receipt(con, uid, item, connection, own_jobs))
