"""Read supported metrics for exact provider publications and authorized accounts."""

from datetime import datetime, timezone
import json
import re
from urllib.parse import quote

from flask import abort, render_template, request
from werkzeug.exceptions import HTTPException

from browser_account_security import json_mutation, private, same_origin, secure_site
import facebook_upload
import library_privacy
import linkedin_upload
from team_accounts import SESSION_MARKER
from workspace_oauth import response_object
import x_upload
import youtube_upload


PROVIDERS = {
    "youtube": "YouTube", "facebook": "Facebook Pages", "linkedin": "LinkedIn Company Pages", "x": "X",
}
FIELDS = ("views", "impressions", "likes", "comments", "shares")
MARKER = "X-CuePorch-Social-Metrics"
TIMEOUT = (4, 10)
YOUTUBE_DATA = "https://www.googleapis.com/youtube/v3"
YOUTUBE_REPORTS = "https://youtubeanalytics.googleapis.com/v2/reports"
PAGE_SIZE = 25
JOB = re.compile(r"(youtube|facebook|linkedin|x)-[0-9a-f]{32}")


def object_value(value):
    return value if isinstance(value, dict) else {}


def rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def metric(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def exact_row(value, **identity):
    matches = [item for item in rows(value) if all(item.get(key) == match for key, match in identity.items())]
    return matches[0] if len(matches) == 1 else {}


def oauth_get(connection, revision, address, params=None, headers=None):
    with connection.api(revision, "GET", address, params=params, headers=headers, timeout=TIMEOUT) as response:
        if response.status_code in (400, 401, 402, 403, 404, 422, 429):
            abort(response.status_code)
        if response.status_code != 200:
            abort(502)
        return response_object(response)


def optional(get, address, params=None):
    try:
        return get(address, params)
    except HTTPException as error:
        if error.code in (400, 401, 403, 404, 422, 502):
            return {}
        raise


def youtube_metrics(connection, revision, remote, _destination):
    if not youtube_upload.VIDEO_ID.fullmatch(remote):
        abort(404)

    def get(address, params):
        return oauth_get(connection, revision, address, params)
    channels = get(YOUTUBE_DATA + "/channels", {"mine": "true", "part": "id"})
    video = exact_row(get(YOUTUBE_DATA + "/videos", {"part": "snippet,statistics", "id": remote}).get("items"), id=remote)
    channel = object_value(video.get("snippet")).get("channelId")
    if not isinstance(channel, str) or not exact_row(channels.get("items"), id=channel):
        abort(404)
    values = object_value(video.get("statistics"))
    result = {name: metric(values.get(source)) for name, source in (
        ("views", "viewCount"), ("likes", "likeCount"), ("comments", "commentCount"),
    )}
    shares = optional(get, YOUTUBE_REPORTS, {
        "ids": "channel==MINE", "filters": "video==" + remote, "metrics": "shares",
        "startDate": "2005-04-23", "endDate": datetime.now(timezone.utc).date().isoformat(),
    })
    report = shares.get("rows")
    header = shares.get("columnHeaders")
    if (isinstance(report, list) and len(report) == 1 and isinstance(report[0], list) and len(report[0]) == 1
            and exact_row(header, name="shares")):
        result["shares"] = metric(report[0][0])
    return result


def facebook_metrics(connection, revision, remote, destination):
    if not (facebook_upload.ID.fullmatch(remote) and facebook_upload.ID.fullmatch(destination)):
        abort(404)
    with connection.tx() as con:
        tokens = connection.tokens(connection.authorize(con, revision))
    page = object_value(object_value(tokens.get("pages")).get(destination))
    if not page:
        abort(403)

    def get(address, params):
        with connection.tx() as con:
            connection.authorize(con, revision)
        return connection.graph_request("GET", address, page["token"], params, timeout=TIMEOUT)
    address = f"{facebook_upload.GRAPH}/{remote}"
    video = get(address, {"fields": "id,from,comments.limit(0).summary(true)"})
    if video.get("id") != remote or object_value(video.get("from")).get("id") != destination:
        abort(404)
    comments = object_value(object_value(video.get("comments")).get("summary"))
    insight = optional(get, address + "/video_insights", {
        "period": "lifetime",
        "metric": "total_video_views,total_video_reactions_by_type_total,total_video_stories_by_action_type",
    })

    def insight_value(name):
        match = exact_row(insight.get("data"), name=name, period="lifetime")
        values = rows(match.get("values"))
        return values[0].get("value") if len(values) == 1 else None
    reactions = object_value(insight_value("total_video_reactions_by_type_total"))
    stories = object_value(insight_value("total_video_stories_by_action_type"))
    return {
        "views": metric(insight_value("total_video_views")), "likes": metric(reactions.get("like")),
        "comments": metric(comments.get("total_count")), "shares": metric(stories.get("share")),
    }


def linkedin_metrics(connection, revision, remote, destination):
    if not linkedin_upload.POST.fullmatch(remote) or destination != connection.company:
        abort(404)
    organization = "urn:li:organization:" + destination

    def get(endpoint, params=None):
        return oauth_get(connection, revision, linkedin_upload.API + endpoint, params, linkedin_upload.HEADERS)
    post = get("/posts/" + quote(remote, safe=""))
    if post.get("id") != remote or post.get("author") != organization:
        abort(404)
    field = "ugcPosts" if remote.startswith("urn:li:ugcPost:") else "shares"
    stats = optional(get, "/organizationalEntityShareStatistics", {
        "q": "organizationalEntity", "organizationalEntity": organization, field: f"List({remote})",
    })
    result_row = exact_row(stats.get("elements"), organizationalEntity=organization,
                           **{"ugcPost" if field == "ugcPosts" else "share": remote})
    values = object_value(result_row.get("totalShareStatistics"))
    result = {name: metric(values.get(source)) for name, source in (
        ("impressions", "impressionCount"), ("likes", "likeCount"),
        ("comments", "commentCount"), ("shares", "shareCount"),
    )}
    if field == "ugcPosts":
        views = optional(get, "/videoAnalytics", {"q": "entity", "entity": remote, "type": "VIDEO_VIEW"})
        result["views"] = metric(exact_row(views.get("elements"), entity=remote, statisticsType="VIDEO_VIEW").get("value"))
    return result


def x_metrics(connection, revision, remote, destination):
    if not x_upload.ID.fullmatch(remote) or not x_upload.ID.fullmatch(destination):
        abort(404)
    with connection.tx() as con:
        if destination not in connection.pages(con):
            abort(403)
    result = oauth_get(connection, revision, x_upload.API + "/tweets/" + remote, {
        "tweet.fields": "author_id,public_metrics,attachments",
        "expansions": "attachments.media_keys", "media.fields": "public_metrics,type",
    })
    post = object_value(result.get("data"))
    if post.get("id") != remote or post.get("author_id") != destination:
        abort(404)
    values = object_value(post.get("public_metrics"))
    counts = {name: metric(values.get(source)) for name, source in (
        ("impressions", "impression_count"), ("likes", "like_count"),
        ("comments", "reply_count"), ("shares", "retweet_count"),
    )}
    keys = object_value(post.get("attachments")).get("media_keys")
    if isinstance(keys, list) and len(keys) == 1 and isinstance(keys[0], str):
        media = exact_row(object_value(result.get("includes")).get("media"), media_key=keys[0], type="video")
        counts["views"] = metric(object_value(media.get("public_metrics")).get("view_count"))
    return counts


READERS = {"youtube": youtube_metrics, "facebook": facebook_metrics, "linkedin": linkedin_metrics, "x": x_metrics}


def publication_link(job):
    provider, remote = job["provider"], job["remote"]
    if provider == "youtube" and youtube_upload.VIDEO_ID.fullmatch(remote):
        return "https://www.youtube.com/watch?v=" + remote
    if provider == "linkedin" and linkedin_upload.POST.fullmatch(remote):
        return linkedin_upload.link(remote)
    if provider == "x" and x_upload.ID.fullmatch(remote):
        return x_upload.link(remote)
    if provider == "facebook" and facebook_upload.ID.fullmatch(remote):
        page = object_value(json.loads(job["metadata"])).get("company")
        if isinstance(page, str) and facebook_upload.ID.fullmatch(page):
            return facebook_upload.link(page, remote)
    return None


def register(app, tx, origin, connections, read_works, title_for, operator_name, authorize_editor, team_member):
    def visibility(con, work):
        if request.headers.get("Authorization") != "Bearer " + SESSION_MARKER and operator_name(con):
            return "", None
        if work is None:
            abort(403)
        authorize_editor(con, work)
        member = team_member(con)
        if not member:
            abort(403)
        return member["id"], "team:" + member["id"]

    def eligible(con, work, item):
        return (item and item.get("asset_type", "video") == "video" and not library_privacy.blocked(con, work))

    @app.get("/operator/analytics/social")
    def social_metrics_page():
        secure_site(origin)
        return private(render_template("social_metrics.html", work=request.args.get("video", ""),
                                       team=request.args.get("team") == "1", providers=PROVIDERS))

    @app.get("/api/analytics/social")
    def list_social_metrics():
        secure = secure_site(origin)
        same_origin(secure)
        work = request.args.get("video") or None
        provider = request.args.get("provider") or None
        if provider is not None and provider not in PROVIDERS:
            abort(400)
        cursor = request.args.get("before", "")
        if cursor and not re.fullmatch(r"[1-9][0-9]{0,17}", cursor):
            abort(400)
        with tx() as con:
            owner, actor = visibility(con, work)
            catalog = {item["id"]: item for item in read_works() if work is None or work == item["id"]}
            if work and not eligible(con, work, catalog.get(work)):
                abort(404)
            report = []
            candidates = con.execute("""SELECT rowid AS cursor,* FROM social_publication
                WHERE provider IN ('youtube','facebook','linkedin','x')
                AND state='delivered' AND remote IS NOT NULL
                AND (? IS NULL OR work=?) AND (? IS NULL OR provider=?)
                AND ((? IS NULL AND connection_owner='') OR (actor=? AND connection_owner IN ('',?)))
                AND (? IS NULL OR rowid<?) ORDER BY rowid DESC""",
                (work, work, provider, provider, actor, actor, owner, cursor or None, cursor or None))
            for job in candidates:
                item = catalog.get(job["work"])
                if not eligible(con, job["work"], item):
                    continue
                if len(report) == PAGE_SIZE:
                    break
                report.append({"id": job["id"], "work": job["work"], "title": title_for(con, item),
                               "provider": job["provider"], "link": publication_link(job), "cursor": job["cursor"]})
            next_page = str(report[-1]["cursor"]) if len(report) == PAGE_SIZE else None
            for entry in report:
                del entry["cursor"]
        return private({"publications": report, "next": next_page})

    @app.post("/api/analytics/social/<job_id>")
    def read_social_metrics(job_id):
        secure = secure_site(origin)
        body = json_mutation(secure, MARKER)
        supplied_work = body.get("video")
        if not JOB.fullmatch(job_id) or (supplied_work is not None and not isinstance(supplied_work, str)):
            abort(404)

        def authorize(con):
            owner, actor = visibility(con, supplied_work)
            job = con.execute("""SELECT * FROM social_publication WHERE id=? AND state='delivered'
                AND remote IS NOT NULL AND (? IS NULL OR work=?)
                AND ((? IS NULL AND connection_owner='') OR (actor=? AND connection_owner IN ('',?)))""",
                (job_id, supplied_work, supplied_work, actor, actor, owner)).fetchone()
            if job is None:
                abort(404)
            item = next((entry for entry in read_works() if entry["id"] == job["work"]), None)
            if not eligible(con, job["work"], item):
                abort(404)
            connection = connections[job["provider"]].for_member(job["connection_owner"])
            grant = connection.connection(con)
            return job, connection, grant["revision"] if grant else None

        with tx() as con:
            job, connection, revision = authorize(con)
        values = {}
        status = "disconnected"
        if revision:
            try:
                destination = object_value(json.loads(job["metadata"])).get("company", "")
                if not isinstance(destination, str):
                    abort(404)
                values = READERS[job["provider"]](connection, revision, job["remote"], destination)
                status = "reported" if any(value is not None for value in values.values()) else "unavailable"
            except HTTPException as error:
                status = {401: "permission", 402: "permission", 403: "permission", 404: "unavailable",
                          409: "permission", 429: "rate_limit"}.get(error.code, "unavailable")
            with tx() as con:
                _, _, current_revision = authorize(con)
            if current_revision != revision:
                values, status = {}, "disconnected"
        return private({"status": status, "metrics": {name: values.get(name) for name in FIELDS}})
