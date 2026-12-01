"""Server-side selection for the operator Library page."""

import math
import unicodedata
from datetime import datetime, timezone

from flask import abort


PAGE_SIZE = 100
ORDERS = {"title", "title-desc", "added", "added-desc", "modified", "modified-desc", "long", "short"}


def title_order(value):
    folded = value.casefold()
    # Group accented titles with their base letters and keep a stable order across pages.
    letters = "".join(c for c in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(c))
    return letters, folded, value


def date_order(value):
    if value:
        try:
            date = datetime.fromisoformat(value)
            return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return None


def page(works, args, title, modified, privacy_for, serialize, placement, starred, queue):
    uid = args.get("work")
    if uid:
        found = next((work for work in works if work["id"] == uid), None)
        if found is None:
            abort(404, "This work is no longer in the library.")
        return serialize(found)

    scope = args.get("scope", "library")
    order = args.get("sort", "title")
    kind = args.get("kind", "")
    if (scope not in {"library", "workspace", "starred", "watch-later"} or order not in ORDERS
            or kind not in {"", "video", "folders", "files"}):
        abort(400, "Choose a valid Library view.")
    try:
        page_number = max(1, int(args.get("page", 1)))
    except ValueError:
        abort(400, "Choose a valid Library page.")
    query = args.get("q", "").strip().lower()
    author = args.get("creator", "").strip().lower()
    folder = args.get("folder") or None
    privacy = args.get("privacy", "")
    facets = {}
    if args.get("facets") == "1":
        modes = sorted({privacy_for(work) for work in works})
        creators = sorted({work["source_creator"] for work in works if work.get("source_creator")})[:PAGE_SIZE]
        facets = dict(creators=creators, privacy_modes=modes)
        if privacy not in modes:
            privacy = ""

    def matches(work):
        work_id = work["id"]
        if scope == "starred":
            in_scope = work_id in starred
        elif scope == "watch-later":
            in_scope = work_id in queue
        else:
            in_scope = (scope == "workspace" and query and folder is None) or placement.get(work_id) == folder
        return (in_scope and (not author or author in (work.get("source_creator") or "").lower())
                and (not query or query in title(work).lower())
                and (not kind or (kind == "video") == (work.get("asset_type", "video") == "video"))
                and (not privacy or privacy_for(work) == privacy))

    matches_in_order = [] if kind == "folders" else [work for work in works if matches(work)]
    matches_in_order.sort(key=lambda work: work["id"])
    matches_in_order.sort(key=lambda work: title_order(title(work)), reverse=order == "title-desc")
    if not order.startswith("title"):
        direction = -1 if order == "long" or order.endswith("-desc") else 1

        def numeric_key(work):
            if order in {"long", "short"}:
                value = work.get("duration_seconds")
                return direction * value if isinstance(value, (int, float)) and math.isfinite(value) else math.inf
            value = date_order(work.get("library_added_at") if order.startswith("added") else modified(work))
            return direction * value if value is not None else math.inf

        matches_in_order.sort(key=numeric_key)
    total = len(matches_in_order)
    page_number = min(page_number, max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE))
    start = (page_number - 1) * PAGE_SIZE
    return dict(items=[serialize(work) for work in matches_in_order[start:start + PAGE_SIZE]],
                total=total, page=page_number, page_size=PAGE_SIZE, **facets)
