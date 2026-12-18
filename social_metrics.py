"""Read supported metrics for exact provider publications and authorized accounts."""

import csv
from datetime import datetime, timezone
from io import StringIO
import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from flask import abort, render_template, request, Response
from werkzeug.exceptions import HTTPException

from browser_account_security import json_mutation, private, same_origin, secure_site
import facebook_upload
import library_privacy
from library_registration import csv_cell
import linkedin_profile
import linkedin_upload
import shopify_product_media
from team_accounts import SESSION_MARKER
import tumblr_publication
import tiktok_business
from workspace_oauth import response_object
import x_upload
import youtube_upload


PROVIDERS = {
    "youtube": "YouTube", "facebook": "Facebook Pages", "linkedin": "LinkedIn Company Pages",
    "linkedin-profile": "LinkedIn Profile", "x": "X", "instagram": "Instagram",
    "tiktok": "TikTok Business", "tumblr": "Tumblr", "shopify": "Shopify",
}
FIELDS = ("views", "impressions", "likes", "comments", "shares")
STATUS_ORDER = ("reported", "permission", "unavailable", "rate_limit", "disconnected")
MARKER = "X-CuePorch-Social-Metrics"
TIMEOUT = (4, 10)
YOUTUBE_DATA = "https://www.googleapis.com/youtube/v3"
YOUTUBE_REPORTS = "https://youtubeanalytics.googleapis.com/v2/reports"
PAGE_SIZE = 25
REPORT_LIMIT = 100
MAX_WORKERS = 8
TIKTOK_ADVERTISER = re.compile(r"[0-9]{1,30}")
TUMBLR_POST = re.compile(r"[1-9][0-9]{0,19}")
JOB = re.compile(r"(" + "|".join(sorted(PROVIDERS, key=len, reverse=True)) + r")-[0-9a-f]{32}")
CSV_HEADERS = ("video_id", "video_title", "provider", "provider_name", "destination", "status", "reason", "link", *FIELDS)
DISCONNECTED_REASON = "Connect this provider account."
NO_VALUES_REASON = "The provider returned no supported metrics for this publication."
RECONNECT_REASON = "The provider connection changed or expired. Reconnect this provider account."
UNAVAILABLE_REASON = "The provider could not return metrics for this publication."
HTTP_REASONS = {
    400: ("unavailable", "The provider rejected the analytics request."),
    401: ("permission", "The provider rejected the saved grant. Reconnect and review app permissions."),
    402: ("permission", "The provider requires permission or billing access to read these metrics."),
    403: ("permission", "The provider refused analytics access for this publication. Check the connected account and app permissions."),
    404: ("unavailable", "The provider no longer exposes this publication or its analytics."),
    409: ("permission", "The provider connection changed or expired. Reconnect this provider account."),
    422: ("unavailable", "The provider rejected the analytics request parameters."),
    429: ("rate_limit", "The provider rate limit was reached. Try again later."),
    502: ("unavailable", "The provider analytics service is unavailable. Try again later."),
}


class Unavailable(Exception):
    """The provider connection works, but it does not expose these metrics."""


def empty_metrics():
    return {name: None for name in FIELDS}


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


def instagram_metrics(connection, revision, remote, destination):
    if not (facebook_upload.ID.fullmatch(remote) and facebook_upload.ID.fullmatch(destination)):
        abort(404)
    token = connection.account_token(revision, destination)

    def get(address, params):
        return connection.graph_request("GET", address, token, params, timeout=TIMEOUT)
    address = f"{facebook_upload.GRAPH}/{remote}"
    media = get(address, {"fields": "id,media_type,permalink,like_count,comments_count"})
    if media.get("id") != remote:
        abort(404)
    media_type = media.get("media_type")
    if media_type is not None and media_type not in ("VIDEO", "REELS"):
        abort(404)
    insight = optional(get, address + "/insights", {"metric": "views,impressions,likes,comments,shares"})

    def insight_value(name):
        match = exact_row(insight.get("data"), name=name)
        total = object_value(match.get("total_value"))
        if "value" in total:
            return total.get("value")
        values = rows(match.get("values"))
        return values[0].get("value") if len(values) == 1 else None
    views = insight_value("views")
    if views is None:
        views = insight_value("plays")
    likes = media.get("like_count")
    if likes is None:
        likes = insight_value("likes")
    comments = media.get("comments_count")
    if comments is None:
        comments = insight_value("comments")
    return {
        "views": metric(views), "impressions": metric(insight_value("impressions")),
        "likes": metric(likes), "comments": metric(comments), "shares": metric(insight_value("shares")),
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


def linkedin_profile_metrics(connection, revision, remote, destination):
    if not (linkedin_upload.POST.fullmatch(remote) and linkedin_profile.PROFILE.fullmatch(destination)):
        abort(404)
    with connection.tx() as con:
        if destination not in connection.pages(con):
            abort(403)
    person = "urn:li:person:" + destination

    def get(endpoint, params=None):
        return oauth_get(connection, revision, linkedin_upload.API + endpoint, params, linkedin_upload.HEADERS)
    post = get("/posts/" + quote(remote, safe=""))
    if post.get("id") != remote or post.get("author") != person:
        abort(404)
    stats = optional(get, "/socialActions/" + quote(remote, safe=""))
    likes = object_value(stats.get("likesSummary")).get("totalLikes")
    comments = object_value(stats.get("commentsSummary")).get("totalFirstLevelComments")
    views = optional(get, "/videoAnalytics", {"q": "entity", "entity": remote, "type": "VIDEO_VIEW"})
    return {
        "views": metric(exact_row(views.get("elements"), entity=remote, statisticsType="VIDEO_VIEW").get("value")),
        "likes": metric(likes), "comments": metric(comments),
    }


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


def tiktok_metrics(connection, revision, remote, destination):
    if not (isinstance(remote, str) and tiktok_business._VIDEO_ID_RE.fullmatch(remote)
            and isinstance(destination, str) and TIKTOK_ADVERTISER.fullmatch(destination)):
        abort(404)
    with connection.tx() as con:
        connection.authorize(con, revision)
        if destination not in connection.pages(con):
            abort(403)
    raise Unavailable(
        "TikTok Business does not expose view, impression, like, comment, or share counts "
        "for Asset Library uploads through the connected API."
    )


def tumblr_metrics(connection, revision, remote, destination):
    if not (isinstance(remote, str) and TUMBLR_POST.fullmatch(remote)
            and isinstance(destination, str) and tumblr_publication.BLOG.fullmatch(destination)):
        abort(404)
    with connection.tx() as con:
        connection.authorize(con, revision)
        try:
            pages = connection.pages(con)
        except (KeyError, TypeError):
            abort(502)
        if destination not in pages:
            abort(403)
    raise Unavailable(
        "Tumblr's post API does not expose view, impression, like, comment, or share counts for this post."
    )


def shopify_metrics(connection, revision, remote, destination):
    if not (isinstance(remote, str) and shopify_product_media._VIDEO_RE.fullmatch(remote)
            and isinstance(destination, str) and shopify_product_media.PRODUCT_ID.fullmatch(destination)):
        abort(404)
    with connection.tx() as con:
        connection.authorize(con, revision)
        try:
            connection.store_for(con)
        except (KeyError, TypeError):
            abort(502)
    raise Unavailable(
        "Shopify's Admin API does not expose view, impression, like, comment, or share counts for product media."
    )


READERS = {
    "youtube": youtube_metrics, "facebook": facebook_metrics, "linkedin": linkedin_metrics,
    "linkedin-profile": linkedin_profile_metrics, "x": x_metrics, "instagram": instagram_metrics,
    "tiktok": tiktok_metrics, "tumblr": tumblr_metrics, "shopify": shopify_metrics,
}


def metadata_object(job):
    try:
        data = json.loads(job["metadata"])
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def publication_link(job):
    provider, remote = job["provider"], job["remote"]
    metadata = metadata_object(job)
    if not isinstance(remote, str):
        return None
    if provider == "youtube" and youtube_upload.VIDEO_ID.fullmatch(remote):
        return "https://www.youtube.com/watch?v=" + remote
    if provider in ("linkedin", "linkedin-profile") and linkedin_upload.POST.fullmatch(remote):
        return linkedin_upload.link(remote)
    if provider == "x" and x_upload.ID.fullmatch(remote):
        return x_upload.link(remote)
    if provider == "facebook" and facebook_upload.ID.fullmatch(remote):
        page = metadata.get("company")
        if isinstance(page, str) and facebook_upload.ID.fullmatch(page):
            return facebook_upload.link(page, remote)
    if provider == "tumblr" and TUMBLR_POST.fullmatch(remote):
        blog = metadata.get("company")
        if isinstance(blog, str) and tumblr_publication.BLOG.fullmatch(blog):
            return f"https://www.tumblr.com/{blog}/{remote}"
    if provider == "tiktok" and tiktok_business._VIDEO_ID_RE.fullmatch(remote):
        company = metadata.get("company")
        if isinstance(company, str) and TIKTOK_ADVERTISER.fullmatch(company):
            return "https://ads.tiktok.com/"
    if provider == "shopify" and shopify_product_media._VIDEO_RE.fullmatch(remote):
        product, shop = metadata.get("company"), metadata.get("shop")
        if isinstance(product, str) and shopify_product_media.PRODUCT_ID.fullmatch(product) and isinstance(shop, str):
            try:
                domain = shopify_product_media.shop_domain(shop)
            except HTTPException:
                return None
            return f"https://{domain}/admin/products/{product.rsplit('/', 1)[-1]}"
    return None


def measure(job, connection, revision, destination):
    if not revision:
        return "disconnected", empty_metrics(), DISCONNECTED_REASON
    try:
        if not isinstance(destination, str):
            abort(404)
        values = READERS[job["provider"]](connection, revision, job["remote"], destination)
        values = {name: values.get(name) for name in FIELDS}
        if any(value is not None for value in values.values()):
            return "reported", values, None
        return "unavailable", empty_metrics(), NO_VALUES_REASON
    except Unavailable as error:
        return "unavailable", empty_metrics(), str(error) or NO_VALUES_REASON
    except HTTPException as error:
        if getattr(error, "reconnect", False):
            return "disconnected", empty_metrics(), RECONNECT_REASON
        status, reason = HTTP_REASONS.get(error.code, ("unavailable", UNAVAILABLE_REASON))
        return status, empty_metrics(), reason


def measure_all(pending, max_workers=MAX_WORKERS):
    """Run provider lookups in a bounded pool; results follow input order.

    Readers open their own short-lived SQLite connections and HTTP requests, and
    OAuth refresh is serialised by the connection lock, so only network lookups
    run on workers; callers keep their own transaction on the calling thread.
    An unexpected error is re-raised (first in input order) after every sibling finishes.
    """
    def one(item):
        _entry, job, connection, revision, destination = item
        return measure(job, connection, revision, destination if isinstance(destination, str) else None)
    items = list(pending)
    if len(items) <= 1:
        return [one(item) for item in items]
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(items))),
                            thread_name_prefix="social-metrics") as pool:
        futures = [pool.submit(one, item) for item in items]
    return [future.result() for future in futures]


def summarize(entries):
    statuses = {}
    for entry in entries:
        statuses[entry["status"]] = statuses.get(entry["status"], 0) + 1
    ordered = {status: statuses[status] for status in STATUS_ORDER if statuses.get(status)}
    for status in sorted(statuses):
        if status not in ordered:
            ordered[status] = statuses[status]
    totals = {}
    reported = {}
    for name in FIELDS:
        known = [entry["metrics"][name] for entry in entries if entry["metrics"].get(name) is not None]
        totals[name] = sum(known) if known else None
        reported[name] = len(known)
    return dict(count=len(entries), statuses=ordered, totals=totals, reported=reported)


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

    def provider_marks():
        names = tuple(PROVIDERS)
        return names, ",".join("?" for _ in names)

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
            names, marks = provider_marks()
            candidates = con.execute(f"""SELECT rowid AS cursor,* FROM social_publication
                WHERE provider IN ({marks})
                AND state='delivered' AND remote IS NOT NULL
                AND (? IS NULL OR work=?) AND (? IS NULL OR provider=?)
                AND ((? IS NULL AND connection_owner='') OR (actor=? AND connection_owner IN ('',?)))
                AND (? IS NULL OR rowid<?) ORDER BY rowid DESC""",
                names + (work, work, provider, provider, actor, actor, owner, cursor or None, cursor or None))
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
        destination = metadata_object(job).get("company", "")
        if not isinstance(destination, str):
            destination = None
        status, values, reason = measure(job, connection, revision, destination)
        if revision:
            with tx() as con:
                _, _, current_revision = authorize(con)
            if current_revision != revision:
                values, status, reason = empty_metrics(), "disconnected", DISCONNECTED_REASON
        return private({"status": status, "metrics": {name: values.get(name) for name in FIELDS}, "reason": reason})

    def report_entries(con, video, provider, destination, owner, actor):
        catalog = {item["id"]: item for item in read_works() if video is None or video == item["id"]}
        if video and not eligible(con, video, catalog.get(video)):
            abort(404)
        names, marks = provider_marks()
        sql = f"""SELECT rowid AS cursor,* FROM social_publication
            WHERE provider IN ({marks})
            AND state='delivered' AND remote IS NOT NULL
            AND (? IS NULL OR work=?) AND (? IS NULL OR provider=?)
            AND ((? IS NULL AND connection_owner='') OR (actor=? AND connection_owner IN ('',?)))"""
        params = list(names) + [video, video, provider, provider, actor, actor, owner]
        if destination is not None:
            sql += " AND (CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.company') END)=?"
            params.append(destination)
        sql += " ORDER BY rowid DESC"
        entries, pending, truncated = [], [], False
        for job in con.execute(sql, tuple(params)):
            item = catalog.get(job["work"])
            if not eligible(con, job["work"], item):
                continue
            if len(entries) == REPORT_LIMIT:
                truncated = True
                break
            metadata = metadata_object(job)
            company = metadata.get("company")
            destination_value = company if isinstance(company, str) else None
            entry = {
                "id": job["id"], "work": job["work"], "title": title_for(con, item),
                "provider": job["provider"], "provider_name": PROVIDERS[job["provider"]],
                "destination": destination_value, "link": publication_link(job),
                "status": "disconnected", "reason": DISCONNECTED_REASON, "metrics": empty_metrics(),
            }
            entries.append(entry)
            connection = connections[job["provider"]].for_member(job["connection_owner"])
            grant = connection.connection(con)
            revision = grant["revision"] if grant else None
            pending.append((entry, job, connection, revision, destination_value or ""))
        return entries, pending, truncated

    @app.get("/api/analytics/social/report")
    @app.get("/api/analytics/social/report.csv")
    def social_report():
        secure = secure_site(origin)
        same_origin(secure)
        video = request.args.get("video") or None
        provider = request.args.get("provider") or None
        if provider is not None and provider not in PROVIDERS:
            abort(400)
        destination = request.args.get("destination")
        if destination == "":
            destination = None
        if destination is not None and (
                len(destination) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in destination)):
            abort(400)
        default_format = "csv" if request.path.endswith(".csv") else "json"
        output_format = request.args.get("format") or default_format
        if output_format not in ("json", "csv"):
            abort(400)
        with tx() as con:
            owner, actor = visibility(con, video)
            entries, pending, truncated = report_entries(con, video, provider, destination, owner, actor)

        for (entry, *_rest), (status, values, reason) in zip(pending, measure_all(pending)):
            entry["status"], entry["metrics"], entry["reason"] = status, values, reason

        if pending:
            with tx() as con:
                if actor is not None:
                    visibility(con, video)
                current_catalog = {item["id"]: item for item in read_works()}
                for entry, job, connection, revision, _destination in pending:
                    row = con.execute(
                        "SELECT state,remote,connection_owner,provider,work FROM social_publication WHERE id=?",
                        (job["id"],),
                    ).fetchone()
                    if (row is None or row["state"] != "delivered" or row["remote"] != job["remote"]
                            or row["work"] != job["work"] or row["provider"] != job["provider"]
                            or row["connection_owner"] != job["connection_owner"]
                            or not eligible(con, job["work"], current_catalog.get(job["work"]))):
                        entry["status"] = "unavailable"
                        entry["metrics"] = empty_metrics()
                        entry["reason"] = "This publication is no longer available."
                        continue
                    current = connection.connection(con)
                    current_revision = current["revision"] if current else None
                    if current_revision != revision:
                        entry["status"] = "disconnected"
                        entry["metrics"] = empty_metrics()
                        entry["reason"] = DISCONNECTED_REASON

        if output_format == "csv":
            output = StringIO()
            writer = csv.writer(output)
            writer.writerow(CSV_HEADERS)
            for entry in entries:
                values = []
                for name in FIELDS:
                    value = entry["metrics"][name]
                    values.append("" if value is None else csv_cell(value))
                writer.writerow([
                    csv_cell(entry["work"]), csv_cell(entry["title"]), csv_cell(entry["provider"]),
                    csv_cell(entry["provider_name"]), csv_cell(entry["destination"] or ""),
                    csv_cell(entry["status"]), csv_cell(entry["reason"] or ""),
                    csv_cell(entry["link"] or ""), *values,
                ])
            response = Response(output.getvalue(), mimetype="text/csv", headers={
                "Content-Disposition": 'attachment; filename="cueporch-social-report.csv"',
                "Cache-Control": "no-store",
                "X-CuePorch-Report-Truncated": "true" if truncated else "false",
                "X-CuePorch-Report-Limit": str(REPORT_LIMIT),
            })
            return private(response)

        summary = summarize(entries)
        videos, destinations = {}, {}
        for entry in entries:
            video_group = videos.setdefault(entry["work"], {
                "work": entry["work"], "title": entry["title"], "_entries": [],
            })
            video_group["_entries"].append(entry)
            key = (entry["provider"], entry["destination"])
            destination_group = destinations.setdefault(key, {
                "provider": entry["provider"], "provider_name": entry["provider_name"],
                "destination": entry["destination"], "_entries": [],
            })
            destination_group["_entries"].append(entry)
        video_report = []
        for group in videos.values():
            group_fields = summarize(group.pop("_entries"))
            video_report.append({**group, **group_fields})
        destination_report = []
        for group in destinations.values():
            group_fields = summarize(group.pop("_entries"))
            destination_report.append({**group, **group_fields})
        return private({
            "filters": {"video": video, "provider": provider, "destination": destination},
            "publications": entries, "videos": video_report, "destinations": destination_report,
            "truncated": truncated, **summary,
        })
