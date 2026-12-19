"""Durable, versioned editor drafts keyed to archived source media."""

from copy import deepcopy
from datetime import datetime, timezone
from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
import uuid

from flask import abort, request, send_file, url_for
from itsdangerous import BadSignature, URLSafeTimedSerializer

from catalog import video_version_key
from library_appearance import font_blob
from library_languages import tracks_for, track_language
from library_protected_media import managed as protected_media_managed
from media_tools import video_properties
import subtitles
from team_brand_kits import written_kit
from timeline_cards import normalize_card
from timeline_text import normalize_text
from timeline_text_motion import prepare_text
import timeline_stickers
import timeline_templates
import timeline_graphics
import timeline_projects


SCHEMA = """
CREATE TABLE IF NOT EXISTS video_editor_project(
 work TEXT NOT NULL, actor TEXT NOT NULL, revision TEXT NOT NULL, base TEXT NOT NULL,
 contents TEXT NOT NULL, updated TEXT NOT NULL, PRIMARY KEY(work,actor));
""" + timeline_projects.SCHEMA + timeline_templates.SCHEMA
SIZES = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (720, 720), "4:3": (960, 720)}
DEFAULT = {"ratio": "16:9", "color": "182629", "clips": [], "music": None, "brand": None}
VIDEO_FORMATS = ("mp4", "mov", "webm", "mkv")


def find_cut(work, key):
    for cut in (work, *reversed(work.get("versions_history", []))):
        if video_version_key(cut) == key:
            return cut
    abort(409, "One of the source cuts is no longer available.")


def video_source(root, cut):
    assets = sorted(
        (file for file in cut["files"]
         if file["role"] in ("original", "playback") and file["format"] in VIDEO_FORMATS),
        key=lambda file: file["role"] != "original",
    )
    for file in assets:
        media = root / "objects" / file["sha256"]
        info = video_properties(str(media))
        if info.get("duration", 0) and info.get("width") and media.is_file():
            return media, info
    abort(422, "One of the sources has no readable video copy.")


def valid_range(source, limit):
    first, last = source.get("start"), source.get("end")
    if (type(first) is not int or type(last) is not int or first < 0
            or last - first < 100 or last > limit):
        abort(422, "Keep at least 0.1 seconds within each source clip.")
    return first, last


def selected_brand(con, brand):
    if brand is None:
        return None
    if not isinstance(brand, dict) or not all(isinstance(brand.get(key), str) for key in ("id", "revision")):
        abort(422, "Choose a saved brand kit for this timeline.")
    return written_kit(con, brand["id"], brand["revision"])


def timeline_brand_font(con, brand):
    digest = (brand or {}).get("style", {}).get("custom_font")
    if not digest:
        return None
    asset = font_blob(con, digest)
    if asset is None:
        raise ValueError("The brand kit's retained font is unavailable.")
    return asset["content"]


def _active_team_member(con, actor):
    if not isinstance(actor, str) or not actor.startswith("team:"):
        return None
    return con.execute("""SELECT m.* FROM team_member m
        WHERE m.id=? AND m.removed IS NULL
          AND NOT EXISTS(SELECT 1 FROM team_member_suspension s WHERE s.member=m.id)""",
        (actor[5:],)).fetchone()


def authorize_actor(con, actor, uid, capability="media"):
    if not isinstance(actor, str) or not actor.startswith("team:"):
        return actor
    if not isinstance(uid, str) or not uid:
        abort(404)
    import team_accounts
    member = _active_team_member(con, actor)
    if not member or not team_accounts.member_can(con, member, capability, work_id=uid):
        abort(404)
    return actor


def authorize_actor_role(con, actor, capability="media"):
    if not isinstance(actor, str) or not actor.startswith("team:"):
        return actor
    import team_accounts
    member = _active_team_member(con, actor)
    if not member or not team_accounts.member_can(con, member, capability):
        abort(404)
    return actor


def reference_loader(con, actor, load_work, capability="media"):
    def load(uid):
        authorize_actor(con, actor, uid, capability)
        return load_work(uid)
    return load


def referenced_work_ids(settings):
    found = []
    brand = settings.get("brand") if isinstance(settings, dict) else None
    brand = brand if isinstance(brand, dict) else {}
    clips = settings.get("clips") if isinstance(settings, dict) else None
    for item in (brand.get("intro"), *(clips if isinstance(clips, list) else []), brand.get("outro")):
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("work"), str) and item["work"]:
            found.append(item["work"])
        sticker = item.get("sticker")
        if isinstance(sticker, dict) and isinstance(sticker.get("work"), str) and sticker["work"]:
            found.append(sticker["work"])
    music = settings.get("music") if isinstance(settings, dict) else None
    if isinstance(music, dict) and isinstance(music.get("work"), str) and music["work"]:
        found.append(music["work"])
    return list(dict.fromkeys(found))


def normalize(raw, get_work, root, con):
    if not isinstance(raw, dict):
        abort(422, "Enter valid editor settings.")
    ratio, color, raw_clips = raw.get("ratio"), raw.get("color"), raw.get("clips")
    if (not isinstance(ratio, str) or ratio not in SIZES or not isinstance(color, str)
            or not re.fullmatch("[a-fA-F0-9]{6}", color)
            or not isinstance(raw_clips, list) or len(raw_clips) > 128):
        abort(422, "Choose a canvas, a background color and up to 128 source clips.")
    brand = selected_brand(con, raw.get("brand"))
    has_font = bool((brand or {}).get("style", {}).get("custom_font"))
    clips = []

    for item in raw_clips:
        if not isinstance(item, dict):
            abort(422, "Choose a source for each clip.")
        graphic = timeline_graphics.normalize_graphic(item.get("graphic"))
        sticker = timeline_stickers.normalize_sticker(item.get("sticker"), get_work, find_cut)
        text_layers = normalize_text(item.get("text_layers"), brand_font=has_font)
        if "card" in item:
            clip = normalize_card(item)
            if graphic is not None:
                clip["graphic"] = graphic
            if sticker is not None:
                clip["sticker"] = sticker
            if text_layers:
                clip["text_layers"] = text_layers
            clips.append(clip)
            continue
        if not isinstance(item.get("work"), str):
            abort(422, "Choose a source for each clip.")
        work = get_work(item["work"])
        if work.get("asset_type", "video") != "video":
            abort(422, "Only video works can be added to the video track.")
        source = find_cut(work, item.get("cut"))
        _, info = video_source(root, source)
        start, end = valid_range(item, round(info["duration"] * 1000))
        clip = dict(work=work["id"], cut=video_version_key(source), start=start, end=end)
        if graphic is not None:
            clip["graphic"] = graphic
        if sticker is not None:
            clip["sticker"] = sticker
        if text_layers:
            clip["text_layers"] = text_layers
        clips.append(clip)

    music = raw.get("music")
    if music is not None:
        if not isinstance(music, dict) or not isinstance(music.get("work"), str):
            abort(422, "Choose an audio work for the music track.")
        work = get_work(music["work"])
        start, gain = music.get("start"), music.get("gain")
        if (work.get("asset_type") != "audio" or type(start) is not int or start < 0
                or type(gain) is not int or not 0 <= gain <= 100
                or (work.get("duration_seconds") and start >= work["duration_seconds"] * 1000)):
            abort(422, "Choose a valid audio offset and volume.")
        music = dict(work=work["id"], cut=video_version_key(work), start=start, gain=gain)
    return dict(ratio=ratio, color=color.lower(), clips=clips, music=music, brand=brand)


def project(con, root, work, actor, standalone=None):
    uid = work["id"]
    row = con.execute("SELECT * FROM video_editor_project WHERE work=? AND actor=?", (uid, actor)).fetchone()
    current = video_version_key(work)
    if row:
        job = con.execute("SELECT id,state,result,error FROM video_editor_job WHERE work=? AND actor=? AND revision=?",
                          (uid, actor, row["revision"])).fetchone()
        result = dict(revision=row["revision"], base=row["base"], current=current,
                      draft=True, settings=json.loads(row["contents"]), updated=row["updated"],
                      job=dict(job) if job else None)
    else:
        defaults = deepcopy(DEFAULT)
        if not standalone:
            _, info = video_source(root, work)
            defaults["clips"].append(dict(work=uid, cut=current, start=0, end=round(info["duration"] * 1000)))
        result = dict(revision=None, base=current, current=current, draft=False, settings=defaults, updated=None)
    if standalone:
        result["title"] = work.get("title")
        result["standalone"] = True
    return result


def register(app, tx, staff, get_work, root, signing_key, authorize=None):
    def actor_for(con, uid, capability="media"):
        return authorize(con, uid, capability) if authorize is not None else staff()

    signer = URLSafeTimedSerializer(signing_key, salt="cueporch-timeline-preview")
    timeline_templates.register_templates(app, tx, staff, SIZES)
    timeline_graphics.register_graphics(app, staff, SIZES)
    timeline_projects.register(app, tx, staff)

    @app.post("/api/library/timeline-stickers/preview")
    def preview_timeline_sticker():
        request.max_content_length = 4096
        body = request.get_json()
        if (not isinstance(body, dict) or not isinstance(body.get("ratio"), str)
                or body["ratio"] not in SIZES
                or not isinstance(body.get("sticker"), dict)):
            abort(422, "Choose a valid sticker and canvas.")
        with tx() as con:
            work_id = body["sticker"].get("work")
            if not isinstance(work_id, str) or not work_id:
                abort(422, "Sticker work must be a non-empty string.")
            actor = actor_for(con, work_id, "media")
            load_work = reference_loader(con, actor, lambda selected: get_work(con, selected))
            sticker = timeline_stickers.normalize_sticker(
                body["sticker"], load_work, find_cut)
            work = load_work(sticker["work"])
            cut = find_cut(work, sticker["cut"])
            try:
                source = timeline_stickers.sticker_source(root, cut)
            except ValueError as exc:
                abort(422, str(exc))
        width, height = SIZES[body["ratio"]]
        scale = 240 / max(width, height)
        canvas240 = (round(width * scale), round(height * scale))
        with tempfile.TemporaryDirectory() as scratch:
            try:
                path, _x, _y = timeline_stickers.prepare_sticker(
                    source, Path(scratch), canvas240, sticker, preview=True)
            except ValueError as exc:
                abort(422, str(exc))
            data = Path(path).read_bytes()
        response = send_file(BytesIO(data), mimetype="image/png", max_age=0)
        response.cache_control.no_store = True
        response.cache_control.private = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.post("/api/library/timeline-texts/preview")
    def preview_timeline_text():
        staff()
        request.max_content_length = 8192
        body = request.get_json(silent=True) or {}
        if not isinstance(body, dict):
            abort(422)
        ratio = body.get("ratio")
        if not isinstance(ratio, str) or ratio not in SIZES:
            abort(422)
        with tx() as con:
            brand = selected_brand(con, body.get("brand"))
            try:
                font = timeline_brand_font(con, brand)
            except ValueError as exc:
                abort(409, str(exc))
        layers = normalize_text(body.get("text"), brand_font=font is not None)
        if not layers:
            abort(422)
        w, h = SIZES[ratio]
        factor = 480.0 / max(w, h)
        size = (max(1, round(w * factor)), max(1, round(h * factor)))
        with tempfile.TemporaryDirectory() as scratch:
            out_path = prepare_text(layers, size, Path(scratch) / "preview.png", brand_font=font)
            data = out_path.read_bytes()
        response = send_file(BytesIO(data), mimetype="image/png", max_age=0)
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def preview_for(con, uid, version):
        if protected_media_managed(con, uid):
            abort(404)
        work = get_work(con, uid)
        if work.get("asset_type", "video") != "video":
            abort(404)
        cut = find_cut(work, version)
        playable = [item for item in cut["files"]
                    if item["role"] in ("original", "playback") and item["format"] in ("mp4", "webm")]
        return min(playable, key=lambda item: item["role"] != "playback") if playable else None

    @app.post("/api/library/work/<uid>/timeline/preview")
    def issue_timeline_preview(uid):
        request.max_content_length = 4096
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("cut"), str):
            abort(422, "Choose a retained clip.")
        with tx() as con:
            actor_for(con, uid, "media")
            preview = preview_for(con, uid, body["cut"])
        if preview is None:
            abort(422, "A browser-playable copy is unavailable for this cut.")
        token = signer.dumps([uid, body["cut"]])
        return dict(preview=url_for("timeline_preview_media", ticket=token))

    @app.get("/editor-preview/<ticket>")
    def timeline_preview_media(ticket):
        try:
            uid, version = signer.loads(ticket, max_age=600)
        except (ValueError, BadSignature):
            abort(404)
        with tx() as con:
            preview = preview_for(con, uid, version)
        path = root / "objects" / preview["sha256"] if preview else None
        if path is None or not path.is_file():
            abort(404)
        response = send_file(path, mimetype="video/" + preview["format"], conditional=True, max_age=0)
        response.cache_control.no_store = True
        response.cache_control.private = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/library/work/<uid>/timeline/transcript")
    def timeline_transcript(uid):
        with tx() as con:
            actor_for(con, uid, "media")
            work = get_work(con, uid)
            cut = find_cut(work, request.args.get("cut"))
            choices = {track_language(track): track for track in tracks_for(work, cut, vtt_only=False)
                       if track["format"] in ("vtt", "srt")}
            language = request.args.get("language")
            if language is None:
                return dict(languages=list(choices))
            if language not in choices:
                abort(404)
            track = choices[language]
        path = root / "objects" / track["sha256"]
        try:
            cues = subtitles.parse(path.read_bytes(), track["format"])
        except (ValueError, OSError):
            abort(422, "This subtitle track could not be loaded.")
        return dict(cues=cues)

    @app.route("/api/library/work/<uid>/timeline", methods=["GET", "PUT", "DELETE"])
    def edit_project(uid):
        with tx() as con:
            actor = actor_for(con, uid, "media")
            work, draft = timeline_projects.target(con, uid, actor, get_work)
            if work.get("asset_type", "video") != "video":
                abort(404)
            previous = project(con, root, work, actor, standalone=draft)
            if request.method == "GET":
                return previous
            request.max_content_length = 128 * 1024
            body = request.get_json()
            if not isinstance(body, dict) or "revision" not in body or body["revision"] != previous["revision"]:
                abort(409, "A newer draft exists. Reopen the editor to recover it.")
            if request.method == "DELETE":
                con.execute("DELETE FROM video_editor_project WHERE work=? AND actor=?", (uid, actor))
                return project(con, root, work, actor, standalone=draft)
            if body.get("base") != previous["current"]:
                abort(409, "The current cut has changed. Reopen the editor before saving.")
            load_work = reference_loader(con, actor, lambda selected: get_work(con, selected))
            settings = normalize(body.get("settings"), load_work, root, con)
            revision = uuid.uuid4().hex
            updated = datetime.now(timezone.utc).isoformat()
            con.execute("""INSERT INTO video_editor_project VALUES(?,?,?,?,?,?)
                           ON CONFLICT(work,actor) DO UPDATE SET revision=excluded.revision,
                             base=excluded.base, contents=excluded.contents, updated=excluded.updated""",
                        (uid, actor, revision, previous["current"], json.dumps(settings), updated))
            result = dict(revision=revision, base=previous["current"], current=previous["current"],
                          draft=True, settings=settings, updated=updated)
            if draft:
                result["title"] = work.get("title")
                result["standalone"] = True
            return result
