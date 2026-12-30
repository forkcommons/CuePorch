"""Public browsing and operator-managed Staff Picks."""

import json
import sqlite3
import uuid
from xml.etree import ElementTree as xml

from flask import Response, abort, make_response, render_template, request, send_file, url_for

import agent_ready
import library_details
import library_showcases
import content_rating
import creator_private_mode
import viewer_locale
import team_branding
import public_search_metadata
import safe_json
from library_privacy import DEFAULTS, decode_settings, playback, unrestricted_for_search
from library_thumbnail import selected_thumbnail, thumbnail_type
from media_tools import format_duration

SCHEMA = """
CREATE TABLE IF NOT EXISTS public_staff_picks(
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision TEXT NOT NULL, items TEXT NOT NULL);
"""
PAGE_SIZE = 24
SITEMAP_NAMESPACE = "http://www.sitemaps.org/schemas/sitemap/0.9"
SITEMAP_LIMIT = 50_000
CATALOG_SECTIONS = (None, "picks", "categories", "channels")


def listing(con, read_works, title_for, permits, item=None):
    works = {work["id"]: work for work in read_works() if item is None or item[1] == work["id"]}
    private = {row[0] for row in con.execute(
        """SELECT item FROM library_deleted_item WHERE kind='work'
           UNION SELECT work FROM case_hold WHERE active=1"""
    )}
    private.update(creator_private_mode.restricted_works(con))
    handoffs = dict(con.execute("SELECT work,state FROM library_peer_handoff"))
    access = {row[0]: decode_settings(row[1], DEFAULTS) for row in con.execute("SELECT work,settings FROM library_privacy")}
    routes = con.execute("SELECT kind,slug,description,public_record FROM route").fetchall()
    protected = {row["slug"] for row in routes if row["public_record"]}
    entries = {}

    def retain(kind, slug, title, work):
        details = library_details.details_for(con, work) if work else {}
        entries[(kind, slug)] = dict(
            kind=kind, slug=slug, title=title, description=details.get("description", ""),
            categories=details.get("categories", []), tags=details.get("tags", []),
            rating=details.get("rating", "unrated"), content=details.get("content", []),
            allow_viewer_collections=details.get("allow_viewer_collections", True),
            added=work.get("library_added_at", "") if work else "",
            image=selected_thumbnail(con, work) if work else None,
            duration_seconds=work.get("duration_seconds") if work else None,
            transcode_status=work.get("transcode_status") if work else None,
        )

    for row in routes:
        kind, slug = row["kind"], row["slug"]
        if (item and item != (kind, slug)) or slug in private or slug in handoffs:
            continue
        if slug in access and slug not in protected:
            continue
        work = works.get(slug) if kind == "work" else None
        retain(kind, slug, row["description"] or (title_for(con, work) if work else slug), work)

    for slug, settings in access.items():
        work = works.get(slug)
        if ((item and item != ("work", slug)) or slug in private or slug in protected
                or handoffs.get(slug) == "pending" or not work
                or settings["visibility"] != "public" or not playback(work) or not permits(work, settings)):
            continue
        retain("work", slug, title_for(con, work), work)
    return entries


def picks(con):
    saved = con.execute("SELECT revision,items FROM public_staff_picks WHERE singleton=1").fetchone()
    if not saved or not isinstance(saved["revision"], str):
        return "", []
    items = safe_json.loads(saved["items"])
    if not isinstance(items, list):
        return "", []
    for item in items:
        if (not isinstance(item, list) or len(item) != 2
                or any(not isinstance(value, str) for value in item)):
            return "", []
    return saved["revision"], [tuple(item) for item in items]


def _short_date(value):
    if isinstance(value, str) and len(value) >= 10 and value[4:5] == "-" and value[7:8] == "-":
        return value[:10]
    return ""


def entry_payload(entry):
    kind, slug = entry["kind"], entry["slug"]
    cover = entry.get("cover") or (
        url_for("discovery_cover", kind=kind, slug=slug, digest=entry["image"])
        if entry["image"] else None
    )
    duration = entry.get("duration_seconds")
    poster_url = (
        url_for("media_poster", uid=slug)
        if kind == "work" and entry.get("image")
        else cover
    )
    return {
        "kind": kind, "slug": slug, "title": entry["title"], "categories": entry["categories"],
        "tags": list(entry.get("tags") or []),
        "added_date": _short_date(entry.get("added")),
        "watch": entry.get("watch") or url_for("watch", kind=kind, slug=slug),
        "cover": cover,
        "poster_url": poster_url,
        "duration_seconds": duration,
        "duration_label": format_duration(duration),
        "transcode_status": entry.get("transcode_status"),
    }


def public_showcases_list(con, entries):
    video_covers = {}
    for entry in entries.values():
        if entry["kind"] != "work":
            continue
        cover = entry.get("cover") or (
            url_for("discovery_cover", kind="work", slug=entry["slug"], digest=entry["image"])
            if entry.get("image") else None
        )
        if cover:
            video_covers[entry["slug"]] = cover
    showcases = []
    for row in con.execute("SELECT id, slug, settings, created FROM video_showcase ORDER BY created DESC"):
        settings = library_showcases.state(row)
        if settings.get("visibility") != "public":
            continue
        if settings.get("channel_listed") and settings.get("channel_access", "public") != "public":
            continue
        cover = None
        if library_showcases.channel_visible(settings) and settings.get("channel_cover"):
            cover = url_for(
                "showcase_channel_cover",
                slug=row["slug"],
                digest=settings["channel_cover"],
            )
        public_ids = [uid for uid in (settings.get("videos") or []) if ("work", uid) in entries]
        if not cover:
            for uid in public_ids:
                if video_covers.get(uid):
                    cover = video_covers[uid]
                    break
        showcases.append({
            "id": row["id"],
            "slug": row["slug"],
            "title": settings["title"],
            "description": settings.get("description", ""),
            "cover": cover,
            "video_count": len(public_ids),
            "url": url_for("showcase_main", slug=row["slug"]),
            "added_date": _short_date(row["created"]),
        })
    return showcases


def ordered(entries):
    # Stable ordering for older records that have no library-added timestamp.
    by_title = sorted(entries, key=lambda item: (item["title"].casefold(), item["kind"], item["slug"]))
    return sorted(by_title, key=lambda item: item["added"] or "", reverse=True)


def matches(entry, terms):
    text = " ".join((entry["title"], entry["description"], *entry["categories"], *entry["tags"])).casefold()
    return all(term in text for term in terms)


def no_store(body):
    response = make_response(body)
    response.cache_control.no_store = True
    return response


def register(app, tx, staff, public_listing, root, institution, viewing_preferences, public_search_allowed, origin):
    @app.get("/robots.txt")
    def robots():
        address = public_search_metadata.origin_url(origin, url_for("sitemap"))
        return Response(
            agent_ready.render_robots_txt(sitemap_url=address, public_origin=bool(address)),
            mimetype="text/plain",
        )

    @app.get("/sitemap.xml")
    @app.get("/sitemap-<int:page>.xml")
    def sitemap(page=None):
        if not origin.startswith("https://"):
            abort(404)
        paths = [url_for("catalog", section=section) for section in CATALOG_SECTIONS]
        with tx(write=False) as con:
            for kind, uid in sorted(public_listing(con)):
                if kind in ("work", "meeting", "channel") and unrestricted_for_search(con, uid):
                    paths.append(url_for("watch", kind=kind, slug=uid))
            for row in con.execute("SELECT * FROM video_showcase ORDER BY slug"):
                values = library_showcases.state(row)
                if library_showcases.search_indexable(con, row, values):
                    paths.append(library_showcases.search_path(row, values))
            for row in con.execute("""
                SELECT p.handle FROM creator_profile p
                JOIN team_member m ON m.id=p.member
                WHERE m.removed IS NULL
                  AND m.role IN ('owner','admin','contributor','contributor_plus')
                  AND p.visible=1
                  AND NOT EXISTS (SELECT 1 FROM creator_private_mode pm
                                  WHERE pm.member=p.member AND pm.enabled=1)
                ORDER BY p.handle
            """):
                paths.append(url_for("creator_page", handle=row["handle"]))
            try:
                series_rows = con.execute("""
                    SELECT s.slug, s.settings FROM live_series_page s
                    JOIN action a ON a.id=s.publication
                    WHERE a.status='eligible' ORDER BY s.slug
                """).fetchall()
            except sqlite3.OperationalError:
                series_rows = []
            for row in series_rows:
                values = safe_json.loads(row["settings"])
                if (isinstance(values, dict) and values.get("visibility") == "public"
                        and not values.get("custom_host")):
                    paths.append(url_for("event_series_view", slug=row["slug"]))
        if page is None and len(paths) > SITEMAP_LIMIT:
            document = xml.Element("sitemapindex", xmlns=SITEMAP_NAMESPACE)
            count = (len(paths) + SITEMAP_LIMIT - 1) // SITEMAP_LIMIT
            for number in range(1, count + 1):
                entry = xml.SubElement(document, "sitemap")
                xml.SubElement(entry, "loc").text = origin + url_for("sitemap", page=number)
        else:
            start = ((page or 1) - 1) * SITEMAP_LIMIT
            if page is not None and (page < 1 or start >= len(paths) or len(paths) <= SITEMAP_LIMIT):
                abort(404)
            document = xml.Element("urlset", xmlns=SITEMAP_NAMESPACE)
            for path in paths[start:start + SITEMAP_LIMIT]:
                entry = xml.SubElement(document, "url")
                xml.SubElement(entry, "loc").text = origin + path
        response = no_store(xml.tostring(document, encoding="UTF-8", xml_declaration=True))
        response.mimetype = "application/xml"
        return response

    @app.get("/")
    @app.get("/watch")
    @app.get("/watch/<any(picks,categories,channels,showcases):section>")
    def catalog(section="explore"):
        query = request.args.get("q", "").strip()[:120]
        category = request.args.get("category", "").strip()[:120]
        tag = request.args.get("tag", "").strip()[:120]
        with tx() as con:
            public_search = public_search_allowed(con)
            if query and not public_search:
                abort(403, "This workspace prohibits public search for signed-in team members.")
            preference = viewing_preferences(con)
            entries = {key: entry for key, entry in public_listing(con).items()
                       if not content_rating.filtered(preference, entry)}
            _, keys = picks(con)
            public_showcases = public_showcases_list(con, entries)
            if section == "channels":
                for row in con.execute("SELECT * FROM video_showcase ORDER BY created DESC"):
                    settings = library_showcases.state(row)
                    if not library_showcases.channel_visible(settings):
                        continue
                    channel_category = settings["channel_category"]
                    entries[("native-channel", row["id"])] = dict(
                        kind="channel",
                        slug=row["slug"],
                        title=settings["title"],
                        description=settings["description"],
                        categories=[channel_category] if channel_category else [],
                        tags=[],
                        added=row["created"],
                        image=None,
                        watch=url_for("showcase_channel", slug=row["slug"]),
                        cover=(
                            url_for(
                                "showcase_channel_cover",
                                slug=row["slug"],
                                digest=settings["channel_cover"],
                            )
                            if settings["channel_cover"] else None
                        ),
                    )
            brand = team_branding.read(con, institution)
        featured = [entries[key] for key in keys if key in entries]
        videos = ordered(entry for entry in entries.values() if entry["kind"] != "channel")
        labels = {}
        tag_labels = {}
        label_source = (
            [entry for entry in entries.values() if entry["kind"] == "channel"]
            if section == "channels" else videos
        )
        for entry in label_source:
            for label in entry["categories"]:
                labels.setdefault(label.casefold(), label)
        for entry in videos:
            for label in entry.get("tags") or ():
                tag_labels.setdefault(label.casefold(), label)
        categories = sorted(labels.values(), key=str.casefold)
        tags = sorted(tag_labels.values(), key=str.casefold)
        if section == "picks":
            videos = featured
        elif section == "channels":
            videos = ordered(entry for entry in entries.values() if entry["kind"] == "channel")
        elif section == "showcases":
            videos = []
        if query:
            terms = query.casefold().split()
            videos = [entry for entry in videos if matches(entry, terms)]
            public_showcases = [
                sc for sc in public_showcases
                if all(t in f"{sc['title']} {sc['description']}".casefold() for t in terms)
            ]
        if category:
            category_key = category.casefold()
            videos = [entry for entry in videos if category_key in (name.casefold() for name in entry["categories"])]
        if tag:
            tag_key = tag.casefold()
            videos = [entry for entry in videos if tag_key in (name.casefold() for name in entry.get("tags") or ())]
        count = (len(videos) + PAGE_SIZE - 1) // PAGE_SIZE
        page = max(1, min(count or 1, request.args.get("page", 1, type=int)))
        start = (page - 1) * PAGE_SIZE
        show_spotlight = section == "explore" and not query and not category and not tag and page == 1
        show_showcases = section == "showcases" or (
            section == "explore" and not query and not category and not tag and page == 1 and bool(public_showcases)
        )

        def page_link(number):
            return url_for("catalog", section=None if section == "explore" else section,
                           page=number, q=query or None, category=category or None, tag=tag or None)

        indexable = not query and not category and not tag and not request.args.get("page") and section != "showcases"
        language = viewer_locale.template_context(preference)
        page_title = {
            "explore": language["viewer_labels"]["public_videos"],
            "picks": language["viewer_labels"]["staff_picks"],
            "categories": language["viewer_labels"]["categories"],
            "channels": language["viewer_labels"]["channels"],
            "showcases": language["viewer_labels"]["showcases"],
        }[section]
        response = no_store(render_template(
            "catalog.html", brand=brand, public_search=public_search, section=section, q=query,
            category=category, categories=categories, tag=tag, tags=tags,
            showcases=public_showcases if show_showcases else [],
            search_metadata=public_search_metadata.metadata(
                origin, url_for("catalog", section=None if section == "explore" else section),
                f"{page_title} · {brand['label']}",
            ) if indexable else None,
            rows=[entry_payload(entry) for entry in videos[start:start + PAGE_SIZE]],
            featured=[entry_payload(entry) for entry in featured[:6]] if show_spotlight else [],
            previous=page_link(page - 1) if page > 1 else None, next_page=page_link(page + 1) if page < count else None,
            **language,
        ))
        if not indexable:
            response.headers["X-Robots-Tag"] = "noindex, follow"
        return response

    @app.get("/watch-cover/<kind>/<slug>/<digest>")
    def discovery_cover(kind, slug, digest):
        if kind != "work":
            abort(404)
        key = (kind, slug)
        with tx() as con:
            entry = public_listing(con, key).get(key)
        if not entry or not entry["image"] or digest != entry["image"]:
            abort(404)
        path = root / "objects" / entry["image"]
        if not path.is_file() or not (media_type := thumbnail_type(path)):
            abort(404)
        response = send_file(path, mimetype=media_type, conditional=False)
        response.cache_control.no_store = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/operator/staff-picks")
    def operator_picks():
        return render_template("staff_picks.html")

    @app.route("/api/watch/staff-picks", methods=("GET", "PUT"))
    def staff_picks():
        staff()
        with tx() as con:
            revision, keys = picks(con)
            entries = {key: entry for key, entry in public_listing(con).items()
                       if entry["kind"] != "channel"}
            if request.method == "PUT":
                body = request.get_json()
                if not isinstance(body, dict) or not isinstance(body.get("items"), list):
                    abort(400, "Choose public videos for Staff Picks.")
                if body.get("revision") != revision:
                    abort(409, "Staff Picks changed. Reload before saving.")
                proposed = []
                for item in body["items"]:
                    if (not isinstance(item, list) or len(item) != 2
                            or any(not isinstance(value, str) for value in item)):
                        abort(400, "Choose public videos for Staff Picks.")
                    proposed.append(tuple(item))
                if len(set(proposed)) != len(proposed) or set(proposed) - (set(entries) | set(keys)):
                    abort(422, "Select each eligible video once.")
                if proposed != keys:
                    revision, keys = uuid.uuid4().hex, proposed
                    con.execute("INSERT OR REPLACE INTO public_staff_picks VALUES(1,?,?)", (revision, json.dumps(keys)))
            return no_store({
                "revision": revision, "items": [list(key) for key in keys],
                "videos": [entry_payload(entry) for entry in ordered(entries.values())],
            })
