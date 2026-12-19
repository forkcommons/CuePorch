"""Render saved projects outside the request and keep restart-safe receipts."""

from collections import defaultdict
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
import hashlib
import json
import uuid

from flask import abort, request
from werkzeug.exceptions import HTTPException

from catalog import VideoReplacement, stage_update_video_version, video_version_key
from library_editing import clip_chapters
from library_interactivity import readable_chapters
from library_languages import save_blob, tracks_for, track_language
from library_timeline import (authorize_actor, authorize_actor_role, find_cut, reference_loader,
                              referenced_work_ids, SIZES, timeline_brand_font, video_source)
import local_model
from media_tools import prepare_screening
from stock_assets import stock_credit, write_credit_metadata
import subtitles
import timeline_cards
import timeline_graphics
import timeline_projects
import timeline_stickers
from timeline_render import Clip, Music, Sticker, render
from timeline_text_motion import prepare_text


SCHEMA = """
CREATE TABLE IF NOT EXISTS video_editor_job(
 id TEXT PRIMARY KEY, work TEXT NOT NULL, actor TEXT NOT NULL, revision TEXT NOT NULL,
 base TEXT NOT NULL, contents TEXT NOT NULL,
 state TEXT NOT NULL, result TEXT, error TEXT, UNIQUE(work,actor,revision));
"""


def public_job(row):
    return {key: row[key] for key in ("id", "state", "result", "error")}


def combined_attachments(root, sources, *, scratch=None, staged=None):
    all_cues = defaultdict(list)
    chapters = {}
    offset = 0
    for item, work, cut in sources:
        start, end = item["start"], item["end"]
        if work is not None:
            for track in tracks_for(work, cut, vtt_only=False):
                if track["format"] not in ("vtt", "srt"):
                    raise ValueError("Convert the subtitle files to WebVTT before combining these videos.")
                language = track_language(track)
                data = (root / "objects" / track["sha256"]).read_bytes()
                for cue in subtitles.parse(data, track["format"]):
                    left, right = max(start, cue["start"]), min(end, cue["end"])
                    if left < right:
                        all_cues[language].append(dict(cue, start=offset + left - start, end=offset + right - start))
            context = dict(work, files=cut["files"], chapters=cut.get("chapters", []))
            for chapter in clip_chapters(readable_chapters(context), start, end):
                second = chapter["timecode"] + (offset + 500) // 1000
                chapters[second] = dict(chapter, timecode=second)
        offset += end - start
    captions = []
    for language, cues in all_cues.items():
        data = subtitles.serialize(cues)
        digest = hashlib.sha256(data).hexdigest()
        if scratch is not None:
            path = Path(scratch) / f"caption-{digest}.vtt"
            path.write_bytes(data)
            if staged is not None:
                staged[digest] = path
            entry = dict(sha256=digest, bytes=len(data))
        else:
            entry = save_blob(root, data)
        captions.append(dict(role="caption", format="vtt", language=language, provenance="Timeline edit", **entry))
    captions = tuple(captions)
    return captions, [entry for second, entry in chapters.items() if second * 1000 < offset]


def register(app, tx, staff, get_work, root, remember_work):
    def authorize_target(con, actor, uid):
        if timeline_projects.draft_for(con, uid, actor) is None:
            authorize_actor(con, actor, uid, "media")
        else:
            authorize_actor_role(con, actor, "media")
    @app.post("/api/library/work/<uid>/timeline/render")
    def queue_video_editor_job(uid):
        actor = staff()
        request.max_content_length = 4096
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("revision"), str):
            abort(422, "Save the timeline before rendering.")
        with tx() as con:
            authorize_target(con, actor, uid)
            work, _ = timeline_projects.target(con, uid, actor, get_work)
            prior = con.execute("SELECT * FROM video_editor_project WHERE work=? AND actor=?", (uid, actor)).fetchone()
            if prior is None or body["revision"] != prior["revision"]:
                abort(409, "Reopen the saved project before rendering.")
            existing = con.execute("""SELECT * FROM video_editor_job WHERE work=? AND actor=? AND revision=?""",
                                   (uid, actor, prior["revision"])).fetchone()
            if existing:
                return public_job(existing), 200 if existing["state"] == "saved" else 202
            if prior["base"] != video_version_key(work):
                abort(409, "The current cut has changed. Save a new draft first.")
            settings = json.loads(prior["contents"])
            if not settings["clips"]:
                abort(422, "Add at least one clip before rendering.")
            job = uuid.uuid4().hex
            con.execute("INSERT INTO video_editor_job VALUES(?,?,?,?,?,?,'queued',NULL,NULL)",
                        (job, uid, actor, prior["revision"], prior["base"], prior["contents"]))
        return dict(id=job, state="queued", result=None, error=None), 202

    @app.get("/api/library/work/<uid>/timeline/render/<job>")
    def editor_job_status(uid, job):
        actor = staff()
        with tx() as con:
            authorize_target(con, actor, uid)
            timeline_projects.target(con, uid, actor, get_work)
            row = con.execute("SELECT * FROM video_editor_job WHERE id=? AND work=? AND actor=?",
                              (job, uid, actor)).fetchone()
        if row is None:
            abort(404)
        return public_job(row)

    def load_job(con, job):
        uid = job["work"]
        actor = job["actor"]
        authorize_target(con, actor, uid)
        load_work = reference_loader(con, actor, lambda selected: get_work(con, selected))
        work, draft = timeline_projects.target(con, uid, actor, get_work)
        for cut in (work, *work.get("versions_history", [])):
            if cut.get("editor_job") == job["id"]:
                if draft:
                    local_model.defer_publication(lambda: remember_work(work))
                    timeline_projects.mark_published(con, uid)
                return video_version_key(cut)
        if video_version_key(work) != job["base"]:
            raise ValueError("The current cut changed before rendering. Open the editor and save a new draft.")
        render_input = json.loads(job["contents"])
        brand = render_input.get("brand") or {}
        ordered = (brand.get("intro"), *render_input["clips"], brand.get("outro"))
        sources = []
        for item in (item for item in ordered if item):
            if "card" in item:
                sources.append((item, None, None))
                continue
            source_work = load_work(item["work"])
            sources.append((item, source_work, find_cut(source_work, item["cut"])))
        music = render_input["music"]
        music_credit = None
        if music:
            music_work = load_work(music["work"])
            source = find_cut(music_work, music["cut"])
            music_credit = stock_credit(music_work, source)
            asset = next(file for file in source["files"] if file["role"] == "original")
            music = Music(root / "objects" / asset["sha256"], music["start"], music["gain"])
        source_credits = tuple(
            None if cut is None else stock_credit(source_work, cut)
            for _, source_work, cut in sources
        )
        stickers = []
        for item, _work, _cut in sources:
            layer = item.get("sticker")
            if not layer:
                stickers.append(None)
                continue
            photo = load_work(layer["work"])
            photo_cut = find_cut(photo, layer["cut"])
            path = timeline_stickers.sticker_source(root, photo_cut)
            credit = stock_credit(photo, photo_cut) or dict(
                source="cueporch-library",
                id=photo["id"],
                revision=video_version_key(photo_cut),
                asset_type="sticker",
            )
            stickers.append((path, credit))
        font = timeline_brand_font(con, brand)
        return render_input, sources, stickers, music, (source_credits, music_credit), font

    def process(job, stopping):
        with tx() as con:
            loaded = load_job(con, job)
        if isinstance(loaded, str):
            return loaded
        settings, sources, stickers, music, attribution, font = loaded
        with TemporaryDirectory(dir=root / "objects", prefix="timeline-") as name:
            scratch = Path(name)
            clips = []
            for (item, _, cut), sticker_info in zip(sources, stickers, strict=True):
                sticker = None
                if sticker_info:
                    sticker = Sticker(*timeline_stickers.prepare_sticker(
                        sticker_info[0], scratch, SIZES[settings["ratio"]], item["sticker"]))
                graphic_path = None
                if item.get("graphic"):
                    img = timeline_graphics.draw_graphic(item["graphic"], SIZES[settings["ratio"]])
                    graphic_path = scratch / (uuid.uuid4().hex + ".png")
                    img.save(graphic_path)
                text_path = None
                if item.get("text_layers"):
                    text_path = prepare_text(item["text_layers"], SIZES[settings["ratio"]],
                                             scratch / (uuid.uuid4().hex + ".png"), brand_font=font)
                if cut is None:
                    path = scratch / (uuid.uuid4().hex + ".png")
                    timeline_cards.draw_card(path, item["card"], SIZES[settings["ratio"]])
                    clips.append(Clip(str(path), 0, item["end"], False, still=True,
                                      graphic=str(graphic_path) if graphic_path else None,
                                      sticker=sticker, text=text_path))
                else:
                    file, info = video_source(root, cut, stopping=stopping)
                    clips.append(Clip(file, item["start"], item["end"], bool(info["audio"]),
                                      graphic=str(graphic_path) if graphic_path else None,
                                      sticker=sticker, text=text_path))
            source_credits, music_credit = attribution
            editor_assets = []
            seen = set()

            def add_asset(entry):
                if not entry:
                    return
                key = (entry.get("source"), entry.get("id"), entry.get("revision"))
                if key in seen:
                    return
                seen.add(key)
                editor_assets.append(entry)

            for idx, (item, _, cut) in enumerate(sources):
                for entry in (cut or {}).get("editor_assets", []):
                    add_asset(entry)
                if "graphic" in item:
                    add_asset({"id": item["graphic"]["id"], "source": "cueporch-built-in", "revision": 1})
                add_asset(source_credits[idx])
                if stickers[idx]:
                    add_asset(stickers[idx][1])
            add_asset(music_credit)
            metadata = write_credit_metadata(scratch / "credits.ffmeta", editor_assets)
            original_path, screening_path = scratch / "timeline.mp4", scratch / "screening.mp4"
            duration = render(original_path, clips, SIZES[settings["ratio"]], settings["color"], music, stopping,
                              credit_metadata=metadata)
            prepare_screening(original_path, screening_path, stopping=stopping, credit_metadata=metadata)
            caption_sources = {}
            captions, chapters = combined_attachments(root, sources, scratch=scratch, staged=caption_sources)
            replacement = VideoReplacement(original_path, screening_path, duration, captions, chapters,
                                           editor_job=job["id"], editor_assets=editor_assets or None,
                                           caption_sources=caption_sources)
            with tx() as con:
                authorize_target(con, job["actor"], job["work"])
                load_work = reference_loader(con, job["actor"], lambda selected: get_work(con, selected))
                for referenced in referenced_work_ids(json.loads(job["contents"])):
                    load_work(referenced)
                work, draft = timeline_projects.target(con, job["work"], job["actor"], get_work)
                prepared, updated = stage_update_video_version(
                    root, job["work"], expected=job["base"], replacement=replacement,
                    new_work=work if draft and not work["files"] else None,
                    on_publish=remember_work)
                local_model.defer_publication(prepared)
                if draft:
                    timeline_projects.mark_published(con, job["work"])
                return video_version_key(updated)

    def render_next(stopping):
        with tx() as con:
            job = con.execute("""SELECT * FROM video_editor_job WHERE state IN ('queued','rendering')
                                 ORDER BY rowid LIMIT 1""").fetchone()
            if not job:
                return False
            con.execute("UPDATE video_editor_job SET state='rendering' WHERE id=?", (job["id"],))
        error, cut = None, None
        try:
            cut = process(job, stopping)
        except InterruptedError:
            return False
        except (HTTPException, ValueError) as issue:
            error = issue.description if isinstance(issue, HTTPException) else str(issue)
        except (OSError, TimeoutExpired):
            error = "A media file could not be read or the render timed out."
        with tx() as con:
            con.execute("UPDATE video_editor_job SET state=?,result=?,error=? WHERE id=?",
                        ("failed" if error else "saved", cut, error, job["id"]))
        return True

    def process_queue(stopping):
        while not stopping.is_set() and render_next(stopping):
            pass

    def start():
        return local_model.start_worker(
            app, root / ".timeline-worker.lock", "CuePorch editor", process_queue, ready=lambda: True)

    return start
