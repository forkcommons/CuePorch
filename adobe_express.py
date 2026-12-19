"""Same-origin workspace broker for Adobe Express media transfers."""

import os
import re
from urllib.parse import urlsplit
import uuid

from flask import abort, render_template, request, send_file

from browser_account_security import is_loopback, private, same_origin, secure_site
import creator_private_mode
import library_actions
import library_privacy
from library_upload import max_upload_bytes
import media_bandwidth


STEP = "adobe_express_transfer"


def exact_origin(value):
    try:
        url = urlsplit(value)
        if (not url.hostname or url.username is not None or url.password is not None
                or value != f"{url.scheme}://{url.netloc}" or url.port == 0):
            return None
        if url.scheme == "https" or url.scheme == "http" and is_loopback(url.hostname):
            return value
    except ValueError:
        return None
    return None


def register(app, tx, origin, staff, operator_name, read_works, root, import_video, enforce_sharing,
             sharing_access):
    allowed = {exact_origin(item.strip()) for item in os.environ.get("CUEPORCH_ADOBE_EXPRESS_ADDON_ORIGINS", "").split(",")}
    allowed.discard(None)

    def site():
        secure = secure_site(origin)
        if origin != "Unknown" and exact_origin(("https://" if secure else "http://") + request.host) != origin:
            abort(403)
        return secure

    def protect(body, status=None):
        response = private(body, status)
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    def access():
        secure = site()
        same_origin(secure)
        source = request.headers.get("X-CuePorch-Adobe-Express")
        if source not in allowed or source == ("https://" if secure else "http://") + request.host:
            abort(403)
        return staff()

    def confirmation_required(con):
        row = con.execute("SELECT required FROM policy WHERE step=?", (STEP,)).fetchone()
        return bool(row and row["required"])

    def require_confirmation(con):
        if confirmation_required(con) and request.headers.get("X-CuePorch-Adobe-Confirm") != "1":
            abort(409, "The workspace requires confirmation for this transfer.")

    def select_media(con, work):
        if (work.get("asset_type", "video") != "video" or library_privacy.blocked(con, work["id"])
                or creator_private_mode.restricted(con, work["id"])):
            return None
        files = library_actions.downloadable_files(con, work)
        candidates = (item for item in files if item["format"] == "mp4" and (root / "objects" / item["sha256"]).is_file())
        return min(candidates, key=lambda item: item["role"] != "playback", default=None)

    @app.get("/operator/adobe-express")
    def adobe_express_picker():
        secure = site()
        source, transfer, operation = (request.args.get(key, "") for key in ("origin", "request", "operation"))
        if (source not in allowed or source == ("https://" if secure else "http://") + request.host
                or not re.fullmatch(r"[0-9a-f]{32}", transfer) or operation not in ("import", "export")):
            abort(404)
        return protect(render_template("adobe_express.html", source=source, transfer=transfer, operation=operation))

    @app.get("/api/integrations/adobe-express/settings")
    def adobe_express_settings():
        access()
        with tx() as con:
            return protect(dict(confirm=confirmation_required(con)))

    @app.get("/api/integrations/adobe-express/videos")
    def adobe_express_videos():
        access()
        with tx() as con:
            return protect([dict(id=work["id"], title=library_actions.title_for(con, work))
                            for work in read_works()
                            if select_media(con, work) and sharing_access(con, work=work["id"])["outbound"]])

    @app.get("/api/integrations/adobe-express/videos/<uuid:uid>")
    def adobe_express_media(uid):
        access()
        with tx() as con:
            enforce_sharing(con, feature="outbound", work=str(uid))
            work = next((work for work in read_works() if work["id"] == str(uid)), None)
            media = select_media(con, work) if work else None
            if not media:
                abort(404)
            require_confirmation(con)
        response = protect(send_file(root / "objects" / media["sha256"], mimetype="video/mp4", conditional=True))
        response.headers["X-Content-Type-Options"] = "nosniff"
        return media_bandwidth.measure(response, tx, str(uid))

    @app.post("/api/integrations/adobe-express/exports")
    def adobe_express_export():
        actor = access()
        with tx() as con:
            require_confirmation(con)
        request.max_content_length = max_upload_bytes()
        incoming = request.files.get("file")
        folder = request.form.get("folder") or None
        try:
            identity = str(uuid.UUID(request.form.get("upload_id", "")))
        except ValueError:
            abort(400, "The export identifier is invalid.")
        if not incoming or incoming.mimetype != "video/mp4" or not incoming.filename or not incoming.filename.lower().endswith(".mp4"):
            abort(415, "Export the current Adobe Express page as MP4.")

        def authorize(con):
            if operator_name(con) != actor:
                abort(403)
            require_confirmation(con)

        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"cueporch/adobe-express/{actor}/{identity}"))
        receipt, status = import_video(actor, uid, incoming.filename, folder, incoming.save, authorize)
        return protect(receipt, status)
