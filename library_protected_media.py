"""Per-video protected delivery policy and installation-bound key custody."""

from base64 import urlsafe_b64encode
from hashlib import sha256
import hmac
import json
import os
import re
from secrets import token_bytes, token_hex, token_urlsafe
import shutil
from subprocess import TimeoutExpired
from threading import Event, Thread
from xml.etree.ElementTree import ParseError

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from filelock import FileLock, Timeout
from flask import Response, abort, jsonify, render_template, request, send_file, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from browser_account_security import json_mutation, private, same_origin, secure_site, token_hash
import fairplay_proxy
import library_peer_handoff
import media_bandwidth
import playready_proxy
import protected_dash_media
import widevine_proxy


SCHEMA = """
CREATE TABLE IF NOT EXISTS library_protected_media(
 work TEXT PRIMARY KEY, state TEXT NOT NULL, pending TEXT, source TEXT,
 generation TEXT, active_source TEXT, kid BLOB, sealed BLOB, issue TEXT);
CREATE TABLE IF NOT EXISTS library_protected_publication(
 work TEXT PRIMARY KEY, job TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS library_protected_widevine(
 generation TEXT PRIMARY KEY, kid BLOB NOT NULL UNIQUE, fingerprint BLOB NOT NULL UNIQUE,
 pssh BLOB, content_key BLOB, credential BLOB, provider TEXT NOT NULL DEFAULT 'widevine');
CREATE TABLE IF NOT EXISTS library_protected_cut(
 work TEXT NOT NULL, cut TEXT NOT NULL, source TEXT NOT NULL,
 parent_generation TEXT NOT NULL, state TEXT NOT NULL,
 generation TEXT, kid BLOB, sealed BLOB, PRIMARY KEY(work,cut));
"""
GENERATION = re.compile(r"[0-9a-f]{32}")
SCRATCH = re.compile(r"\.protected-(?:clear|cipher)-[a-z0-9_]{8}")
DIGEST = re.compile(r"[0-9a-f]{64}")
ARTIFACT = re.compile(r"dash\.mpd|init-stream[01]\.m4s|chunk-stream[01]-[0-9]{5,12}\.m4s")
COOKIE = "cueporch-protected-viewer"
HEADER = "X-CuePorch-Protected-Grant"
AGE = 4 * 3600
DELIVERY = {
    "watch": "/protected-video/<uuid:work>/<generation>",
    "team": "/team/protected-video/<uuid:work>/<generation>",
    "review": "/review/<review>/protected/<uuid:work>/<generation>",
}
PROVIDERS = {"widevine": widevine_proxy, "playready": playready_proxy, "fairplay": fairplay_proxy}


def initialize(con):
    if "provider" not in {row[1] for row in con.execute("PRAGMA table_info(library_protected_widevine)")}:
        con.execute("ALTER TABLE library_protected_widevine ADD COLUMN provider TEXT NOT NULL DEFAULT 'widevine'")


def current(con, work):
    return con.execute("""SELECT p.*, c.provider FROM library_protected_media p
        LEFT JOIN library_protected_widevine c ON c.generation=p.generation WHERE p.work=?""", (work,)).fetchone()


def managed(con, work):
    return current(con, work) is not None


def b64(data):
    return urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def scope(work, generation, source, kid, cut=None):
    prefix = f"{work}:{generation}:{source}:"
    if cut is not None:
        prefix += f"{cut}:"
    return prefix.encode("ascii") + kid


def delivery_available(con, row):
    if not row or not row["generation"] or row["state"] in ("blocked", "handoff"):
        return False
    work = row["work"]
    handoff = library_peer_handoff.get(con, work)
    return (library_peer_handoff.managed_route(con, work) is None
            and (handoff is None or handoff["state"] == "private"))


def retained_cut(con, row, cut):
    return con.execute("""SELECT *,source AS active_source FROM library_protected_cut
        WHERE work=? AND cut=? AND parent_generation=?""",
        (row["work"], cut, row["generation"])).fetchone()


def status(row):
    return dict(state=row["state"], ready=bool(row["generation"]), issue=row["issue"]) if row else {
        "state": "off", "ready": False, "issue": None,
    }


def external_state(con, work, receipts):
    route = library_peer_handoff.managed_route(con, work)
    if route is False or con.execute("""SELECT 1 FROM publication_job WHERE work=? AND want_public=1
            AND status='processing'""", (work,)).fetchone():
        return "blocked", "Resolve the external publication before activation."
    if con.execute("""SELECT 1 FROM social_publication WHERE work=?
            AND (state='unconfirmed' OR (state='queued' AND final_sent=1))""", (work,)).fetchone():
        return "blocked", "The social provider has not confirmed the previous publication."
    failure = con.execute("""SELECT id FROM publication_job WHERE work=? AND want_public=1
                             AND status='failed' ORDER BY rowid DESC LIMIT 1""", (work,)).fetchone()
    if failure:
        reconciled = con.execute(
            "SELECT job FROM library_protected_publication WHERE work=?", (work,)).fetchone()
        if not reconciled or reconciled["job"] != failure["id"]:
            try:
                receipt = json.loads((receipts / (work + ".json")).read_text(encoding="utf-8"))
                video = receipt["video"]
                if receipt["work"] != work or not isinstance(video, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", video):
                    raise ValueError
            except (OSError, TypeError, ValueError, KeyError):
                return "blocked", "Restore the original publishing receipt to verify the failed PeerTube delivery."
            if route not in (None, video) or con.execute("""SELECT 1 FROM publication_job
                    WHERE work=? AND want_public=1 AND status IN ('failed','playable')
                    AND remote IS NOT NULL AND remote<>?""", (work, video)).fetchone():
                return "blocked", "The original PeerTube deliveries could not be matched to one managed copy."
            con.execute("""INSERT INTO library_peer_handoff(work,video,state) VALUES(?,?,'pending')
                ON CONFLICT(work) DO UPDATE SET video=excluded.video,state='pending',attempted=0,error=NULL""", (work, video))
            con.execute("INSERT OR REPLACE INTO library_protected_publication VALUES(?,?)", (work, failure["id"]))
    if route:
        library_peer_handoff.request_handoff(con, work, route)
    handoff = library_peer_handoff.get(con, work)
    if handoff and handoff["state"] != "private":
        return "handoff", "Waiting for the publishing host to confirm the old copy is private."
    if route:
        return "blocked", "Resolve the remaining external route before activation."
    return "queued", None


class ProtectedMedia:
    def __init__(self, tx, root, database, operator, origin):
        self.tx = tx
        self.origin = origin
        self.root = root / "protected-dash"
        self.receipts = database.parent / (database.stem + "-receipts")
        self.legacy_key = AESGCM(hmac.digest(operator.encode(), b"CuePorch protected media custody", "sha256"))
        self.media_key_path = database.parent / (database.stem + ".media-key")
        env_secret = os.environ.get("CUEPORCH_MEDIA_KEY", "").strip()
        if env_secret:
            if len(env_secret) < 24:
                raise ValueError("CUEPORCH_MEDIA_KEY must contain at least 24 characters")
            media_secret = env_secret
        elif self.media_key_path.is_file():
            media_secret = self.media_key_path.read_text(encoding="utf8").strip()
            if len(media_secret) < 24:
                raise ValueError("Stored media key file is invalid")
        else:
            media_secret = token_urlsafe(32)
            tmp_key = self.media_key_path.with_suffix(".media-key.tmp")
            tmp_key.write_text(media_secret, encoding="utf8")
            os.replace(tmp_key, self.media_key_path)
            try:
                os.chmod(self.media_key_path, 0o600)
            except OSError:
                pass
        self.key = AESGCM(hmac.digest(media_secret.encode(), b"CuePorch protected media custody", "sha256"))
        # Retain this fingerprint domain so prior Widevine keys cannot be reused under PlayReady.
        self.provider_fingerprint = hmac.digest(operator.encode(), b"CuePorch used Widevine keys", "sha256")
        self.provider_urls = {name: os.environ.get(f"CUEPORCH_{name.upper()}_PROXY_URL", "") for name in PROVIDERS}
        for url in self.provider_urls.values():
            if url:
                widevine_proxy.endpoint(url)
        self.fairplay_certificate = self.fairplay_packager = None
        if self.provider_urls["fairplay"]:
            cert_path = os.environ.get("CUEPORCH_FAIRPLAY_CERTIFICATE")
            if cert_path:
                self.fairplay_certificate = fairplay_proxy.certificate(cert_path)
            packager_path = os.environ.get("CUEPORCH_FAIRPLAY_PACKAGER")
            if packager_path:
                self.fairplay_packager = fairplay_proxy.packager_path(packager_path)
        self.signer = URLSafeTimedSerializer(operator, salt="cueporch-protected-playback")
        self.objects = root / "objects"
        self.stopping, self.wake = Event(), Event()
        self.lock = FileLock(str(root / ".protected-dash.lock"), timeout=0)

    def provider_binding(self, name, purpose, work, generation, source, kid):
        binding = scope(work, generation, source, kid) + f"{name}-{purpose}:{self.provider_urls[name]}".encode("ascii")
        if name == "fairplay":
            binding += sha256(self.fairplay_certificate or b"").digest()
        return binding

    def seal_provider(self, value, name, purpose, work, generation, source, kid):
        nonce = token_bytes(12)
        binding = self.provider_binding(name, purpose, work, generation, source, kid)
        return nonce + self.key.encrypt(nonce, value, binding)

    def _decrypt(self, value, binding):
        try:
            return self.key.decrypt(value[:12], value[12:], binding)
        except InvalidTag:
            return self.legacy_key.decrypt(value[:12], value[12:], binding)

    def open_provider(self, value, name, purpose, work, generation, source, kid):
        binding = self.provider_binding(name, purpose, work, generation, source, kid)
        return self._decrypt(value, binding)

    def provision_provider(self, con, name, data, work, pending, source):
        if not self.provider_urls[name]:
            abort(409, "Configure the selected trusted HTTPS DRM license proxy on the server first.")
        if name == "fairplay" and (not self.fairplay_certificate or not self.fairplay_packager):
            abort(409, "Configure the FairPlay application certificate and CBCS packager on the server first.")
        try:
            kid, key, pssh, bearer = PROVIDERS[name].provisioning(data)
        except ValueError:
            abort(400, "Invalid DRM provisioning data.")
        if data["source"] != source:
            abort(409, "The submitted rendition digest no longer matches the retained MP4.")
        if pending is None:
            return
        fingerprint = hmac.digest(self.provider_fingerprint, key, "sha256")
        content_key = self.seal_provider(key, name, "content", work, pending, source, kid)
        credential = self.seal_provider(bearer, name, "license", work, pending, source, kid)
        inserted = con.execute("""INSERT OR IGNORE INTO library_protected_widevine
            (generation,kid,fingerprint,pssh,content_key,credential,provider) VALUES(?,?,?,?,?,?,?)""",
            (pending, kid, fingerprint, pssh, content_key, credential, name))
        if not inserted.rowcount:
            abort(409, "DRM provisioning requires a fresh KID and content key.")

    def register_control(self, app, source_for, owner):
        self.source_for = source_for

        @app.get("/operator/videos/<uuid:work>/protected-playback")
        def control_page(work):
            secure_site(self.origin)
            return private(render_template("video_protected_playback.html", work=str(work),
                                           team=request.args.get("team") == "1"))

        @app.route("/api/library/work/<uuid:work>/protected-playback", methods=("GET", "PUT"))
        def control(work):
            secure = secure_site(self.origin)
            same_origin(secure)
            request.max_content_length = 16 * 1024
            event = json_mutation(secure, "X-CuePorch-Team") if request.method == "PUT" else None
            uid = str(work)
            with self.tx() as con:
                owner(con)
                row = current(con, uid)
                source = self.source_for(con, uid)
                if source is None and row is None:
                    abort(404)
                if event is None:
                    return private(status(row) | {"renditionDigest": source})
                action = event.get("action")
                if action in ("enable", "rotate"):
                    providers = PROVIDERS.keys() & event.keys()
                    if len(providers) > 1 or ("keySystem" in event and (providers or event["keySystem"] != "clear-key")):
                        abort(400, "Select exactly one protected playback profile.")
                    if source is None or not (self.objects / source).is_file():
                        abort(409, "This video has no eligible retained MP4.")
                    if row and row["pending"]:
                        abort(409, "A protected generation is already pending.")
                    if row and action == "enable" and row["generation"]:
                        abort(409, "Use Rotate to replace the active generation.")
                    if (row and row["generation"] and row["sealed"] is None
                            and not providers and event.get("keySystem") != "clear-key"):
                        abort(409, "Supply new DRM provisioning or explicitly select clear-key.")
                    con.execute("""UPDATE publication_job SET status='superseded' WHERE work=?
                        AND status IN ('queued','waiting')""", (uid,))
                    state, issue = external_state(con, uid, self.receipts)
                    pending = None if state == "blocked" else token_hex(16)
                    for name in providers:
                        self.provision_provider(con, name, event[name], uid, pending, source)
                    con.execute("""INSERT INTO library_protected_media(work,state,pending,source,issue)
                        VALUES(?,?,?,?,?) ON CONFLICT(work) DO UPDATE SET state=excluded.state,pending=excluded.pending,
                        source=excluded.source,issue=excluded.issue""", (uid, state, pending, source, issue))
                elif action == "withdraw" and row:
                    con.execute("""UPDATE library_protected_media SET state='withdrawn',pending=NULL,generation=NULL,
                        active_source=NULL,kid=NULL,sealed=NULL,issue=NULL WHERE work=?""", (uid,))
                    con.execute("""UPDATE library_protected_widevine SET content_key=NULL,credential=NULL,pssh=NULL
                        WHERE generation IN (?,?)""", (row["pending"], row["generation"]))
                    con.execute("DELETE FROM library_protected_cut WHERE work=?", (uid,))
                else:
                    abort(400, "Choose Enable, Rotate, or Withdraw.")
                row = current(con, uid)
            self.wake.set()
            return private(status(row))

    def prepare_cut(self, con, row, cut, digest):
        if (not delivery_available(con, row) or row["sealed"] is None
                or self.source_for(con, row["work"], cut) != digest
                or not (self.objects / digest).is_file()):
            return None
        ready = retained_cut(con, row, cut)
        if ready is None:
            con.execute("""INSERT INTO library_protected_cut(work,cut,source,parent_generation,state)
                VALUES(?,?,?,?,'queued')""", (row["work"], cut, digest, row["generation"]))
            self.wake.set()
            ready = retained_cut(con, row, cut)
        return ready

    def config(self, row, digest, token, cookie, *, surface="watch", review=None):
        if (not row or not row["generation"] or row["state"] in ("blocked", "handoff")
                or row["active_source"] != digest):
            return None
        generation = row["generation"]
        work = row["work"]
        route = {"work": work, "generation": generation}
        if review is not None:
            route["review"] = review
        key_system = "org.w3.clearkey"
        if row["sealed"] is None:
            provider = row["provider"]
            if provider not in PROVIDERS:
                return None
            key_system = PROVIDERS[provider].KEY_SYSTEM
        grant = self.signer.dumps([surface, review, token, work, generation, token_hash(cookie)])
        player = dict(keySystem=key_system, grant=grant, license=url_for(f"protected_dash_{surface}_license", **route))
        if key_system != "org.w3.clearkey" and os.environ.get("CUEPORCH_DRM_MIN_HDCP"):
            player["minHdcpVersion"] = os.environ["CUEPORCH_DRM_MIN_HDCP"]
        if key_system == fairplay_proxy.KEY_SYSTEM:
            if not self.fairplay_certificate:
                return None
            return player | dict(
                manifest=url_for(f"protected_fairplay_{surface}_artifact", grant=grant, name=fairplay_proxy.MASTER, **route),
                certificate=url_for(f"protected_fairplay_{surface}_certificate", **route),
            )
        return player | dict(manifest=url_for(f"protected_dash_{surface}_artifact", name="dash.mpd", **route))

    def viewer_cookie(self):
        value = request.cookies.get(COOKIE, "")
        return value if re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else token_urlsafe(32)

    def set_cookie(self, response, value):
        response.set_cookie(COOKIE, value, max_age=AGE, path="/", httponly=True, samesite="Strict",
                            secure=secure_site(self.origin))
        response.cache_control.private = True
        response.cache_control.no_store = True

    def register_delivery(self, app, surface, validate_grant):
        def authorize(con, uid, generation, review, grant=None):
            secure = secure_site(self.origin)
            same_origin(secure)
            cookie = request.cookies.get(COOKIE, "")
            if not GENERATION.fullmatch(generation) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie):
                abort(404)
            try:
                source, link, token, work, version, binding = self.signer.loads(
                    request.headers.get(HEADER, "") if grant is None else grant, max_age=AGE)
            except (BadSignature, ValueError, TypeError):
                abort(404)
            if (source, link, work, version, binding) != (surface, review, uid, generation, token_hash(cookie)):
                abort(404)
            digest, cut = validate_grant(con, uid, token, review, secure)
            row = current(con, uid)
            if not delivery_available(con, row):
                abort(404)
            if cut is not None:
                if row["sealed"] is None:
                    abort(404)
                row = retained_cut(con, row, cut)
            if row is None or row["generation"] != generation or row["active_source"] != digest:
                abort(404)
            return row, cut

        @app.get(DELIVERY[surface] + "/<name>", endpoint=f"protected_dash_{surface}_artifact")
        def protected_dash_artifact(work, generation, name, review=None):
            if not ARTIFACT.fullmatch(name):
                abort(404)
            with self.tx() as con:
                authorize(con, str(work), generation, review)
            path = self.root / generation / name
            if not path.is_file():
                abort(404)
            response = private(send_file(path, mimetype="application/dash+xml" if name == "dash.mpd" else
                                         "video/iso.segment", conditional=False, etag=False))
            return media_bandwidth.measure(response, self.tx, str(work))

        @app.get(DELIVERY[surface] + "/fps/<grant>/<name>", endpoint=f"protected_fairplay_{surface}_artifact")
        def protected_fairplay_artifact(work, generation, grant, name, review=None):
            if not fairplay_proxy.ARTIFACT.fullmatch(name):
                abort(404)
            with self.tx() as con:
                row, cut = authorize(con, str(work), generation, review, grant)
                if cut is not None or row["provider"] != "fairplay" or not self.fairplay_certificate:
                    abort(404)
            path = self.root / generation / name
            if not path.is_file() or path.is_symlink():
                abort(404)
            mimetype = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else (
                "audio/mp4" if name.startswith("audio-") else "video/mp4")
            response = private(send_file(path, mimetype=mimetype, conditional=True, etag=False))
            response.headers["Referrer-Policy"] = "no-referrer"
            return media_bandwidth.measure(response, self.tx, str(work))

        @app.get(DELIVERY[surface] + "/certificate", endpoint=f"protected_fairplay_{surface}_certificate")
        def protected_fairplay_certificate(work, generation, review=None):
            with self.tx() as con:
                row, cut = authorize(con, str(work), generation, review)
                if cut is not None or row["provider"] != "fairplay" or not self.fairplay_certificate:
                    abort(404)
            return private(Response(self.fairplay_certificate, mimetype=widevine_proxy.OCTETS))

        @app.post(DELIVERY[surface] + "/license", endpoint=f"protected_dash_{surface}_license")
        def protected_dash_license(work, generation, review=None):
            uid = str(work)
            with self.tx() as con:
                row, cut = authorize(con, uid, generation, review)
                kid = row["kid"]
                wrapped = row["sealed"]
                if wrapped is not None:
                    request.max_content_length = 4096
                    message = request.get_json(silent=True)
                    if not isinstance(message, dict) or message.get("kids") != [b64(kid)] or message.get("type") != "temporary":
                        abort(404)
                    try:
                        clear = self._decrypt(
                            wrapped,
                            scope(uid, generation, row["active_source"], kid, cut),
                        )
                    except (InvalidTag, TypeError, ValueError):
                        abort(404)
                    return private(jsonify(keys=[{"kty": "oct", "kid": b64(kid), "k": b64(clear)}], type="temporary"))
                provider = con.execute("SELECT credential FROM library_protected_widevine WHERE generation=? AND kid=?",
                                       (generation, kid)).fetchone()
                name = row["provider"]
                endpoint = self.provider_urls.get(name)
                if not provider or not provider["credential"] or not endpoint:
                    abort(404)
                try:
                    bearer = self.open_provider(provider["credential"], name, "license",
                                                uid, generation, row["active_source"], kid)
                except InvalidTag:
                    abort(404)
            request.max_content_length = widevine_proxy.CHALLENGE_LIMIT
            if request.mimetype != widevine_proxy.OCTETS or not (challenge := request.get_data()):
                abort(404)
            license_data = widevine_proxy.exchange(endpoint, kid, bearer, challenge)
            with self.tx() as con:
                authorize(con, uid, generation, review)
            if not license_data:
                return private(Response(status=502))
            return private(Response(license_data, mimetype=widevine_proxy.OCTETS))

    def package(self, work, source, cut=None):
        generation = token_hex(16)
        generated = protected_dash_media.package(self.objects / source, self.root / generation, self.stopping)
        nonce = token_bytes(12)
        sealed = nonce + self.key.encrypt(nonce, generated.key, scope(work, generation, source, generated.kid, cut))
        return generation, generated.kid, sealed

    def process(self):
        with self.tx() as con:
            row = con.execute("""SELECT p.* FROM library_protected_media p
                WHERE p.pending IS NOT NULL AND (p.state IN ('queued','rendering') OR
                (p.state='handoff' AND EXISTS (SELECT 1 FROM library_peer_handoff h
                                            WHERE h.work=p.work AND h.state='private'))) ORDER BY rowid LIMIT 1""").fetchone()
            if row is None:
                return False
            work, pending, source = row["work"], row["pending"], row["source"]
            state, issue = external_state(con, work, self.receipts)
            if state != "queued" or self.source_for(con, work) != source:
                state = "failed" if state == "queued" else state
                con.execute("""UPDATE library_protected_media SET state=?,issue=?,
                    pending=CASE WHEN ?='handoff' THEN pending ELSE NULL END WHERE work=?""",
                    (state, issue or "The retained cut changed. Request a new generation.", state, work))
                return True
            con.execute("UPDATE library_protected_media SET state='rendering' WHERE work=?", (work,))
            provider = con.execute("SELECT * FROM library_protected_widevine WHERE generation=?", (pending,)).fetchone()
        try:
            if provider:
                name = provider["provider"]
                if not self.provider_urls.get(name):
                    raise ValueError("The DRM license proxy is unavailable.")
                generation = pending
                path = self.root / generation
                kid = provider["kid"]
                key = self.open_provider(provider["content_key"], name, "content", work, generation, source, kid)
                # An interrupted publication can leave ciphertext at the pending path. It was never active.
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                if name == "fairplay":
                    if not self.fairplay_packager or not self.fairplay_certificate:
                        raise ValueError("FairPlay packaging is unavailable.")
                    fairplay_proxy.package(self.objects / source, path, self.stopping, self.fairplay_packager, kid, key)
                else:
                    protected_dash_media.package(self.objects / source, path, self.stopping,
                        generation=protected_dash_media.GenerationKey(kid, key),
                        signal=(PROVIDERS[name].SYSTEM, provider["pssh"]))
                sealed = None
            else:
                generation, kid, sealed = self.package(work, source)
            with self.tx() as con:
                row = current(con, work)
                if row and row["pending"] == pending:
                    situation, issue = external_state(con, work, self.receipts)
                    if situation != "queued" or self.source_for(con, work) != source:
                        state = "failed" if situation == "queued" else situation
                        con.execute("""UPDATE library_protected_media SET state=?,issue=?,
                            pending=CASE WHEN ?='handoff' THEN pending ELSE NULL END WHERE work=?""",
                            (state, issue or "The retained cut changed. Request a new generation.", state, work))
                    else:
                        con.execute("""UPDATE library_protected_media SET state='ready',pending=NULL,generation=?,
                            active_source=?,kid=?,sealed=?,issue=NULL WHERE work=?""",
                                    (generation, source, kid, sealed, work))
                        if provider:
                            con.execute("UPDATE library_protected_widevine SET content_key=NULL WHERE generation=?",
                                        (generation,))
                        con.execute("DELETE FROM library_protected_cut WHERE work=?", (work,))
        except InterruptedError:
            return False
        except (InvalidTag, OSError, TypeError, ValueError, TimeoutExpired, ParseError):
            with self.tx() as con:
                con.execute("""UPDATE library_protected_media SET state='failed',pending=NULL,
                    issue='Protected packaging failed. Verify the retained file and retry.'
                    WHERE work=? AND pending=?""", (work, pending))
        return True

    def process_cut(self):
        with self.tx() as con:
            row = con.execute("""SELECT c.* FROM library_protected_cut c
                JOIN library_protected_media p ON p.work=c.work AND p.generation=c.parent_generation
                WHERE c.state='queued' AND p.state NOT IN ('blocked','handoff') AND p.sealed IS NOT NULL
                ORDER BY c.rowid LIMIT 1""").fetchone()
            if row is None:
                return False
            work, cut, source, parent = (row[name] for name in ("work", "cut", "source", "parent_generation"))
            eligible = delivery_available(con, current(con, work)) and self.source_for(con, work, cut) == source
        generation = kid = sealed = None
        try:
            if eligible:
                generation, kid, sealed = self.package(work, source, cut)
        except InterruptedError:
            return False
        except (OSError, ValueError, TimeoutExpired, ParseError):
            generation = None
        with self.tx() as con:
            ready = generation and delivery_available(con, current(con, work)) and self.source_for(con, work, cut) == source
            con.execute("""UPDATE library_protected_cut SET state=?,generation=?,kid=?,sealed=?
                WHERE work=? AND cut=? AND parent_generation=? AND state='queued'""",
                ("ready", generation, kid, sealed, work, cut, parent) if ready else
                ("failed", None, None, None, work, cut, parent))
        return True

    def reap(self):
        with self.tx() as con:
            con.execute("""UPDATE library_protected_widevine SET content_key=NULL,credential=NULL,pssh=NULL
                WHERE credential IS NOT NULL AND NOT EXISTS (SELECT 1 FROM library_protected_media p
                    WHERE p.generation=library_protected_widevine.generation OR p.pending=library_protected_widevine.generation)""")
            active = {row[0] for row in con.execute("""
                SELECT generation FROM library_protected_media WHERE generation IS NOT NULL
                UNION SELECT generation FROM library_protected_cut WHERE generation IS NOT NULL""")}
        if self.root.is_dir():
            for path in self.root.iterdir():
                unused = GENERATION.fullmatch(path.name) and path.name not in active
                if (unused or SCRATCH.fullmatch(path.name)) and not path.is_symlink():
                    try:
                        shutil.rmtree(path)
                    except OSError:
                        pass

    def start(self, app):
        def worker():
            while not self.stopping.is_set():
                try:
                    with self.lock:
                        self.reap()
                        if self.process() or self.process_cut():
                            continue
                except Timeout:
                    pass
                except Exception:
                    # Exceptions can originate while handling a key. Use no exception text or locals.
                    app.logger.error("Protected video packaging could not advance.")
                self.wake.wait(2)
                self.wake.clear()

        thread = Thread(target=worker, name="CuePorch protected video", daemon=True)
        thread.start()

        def stop():
            self.stopping.set()
            self.wake.set()
            thread.join(timeout=10)

        return stop
