"""Safe decoding for persisted live event settings."""

import content_rating
import event_schedule
import regional_availability
import safe_json
from werkzeug.exceptions import HTTPException


VISIBILITIES = ("public", "private", "unlisted", "password", "embed_only")
EMBED_MODES = ("anywhere", "disabled", "domains")


def decode(raw):
    saved = safe_json.loads(raw)
    if not isinstance(saved, dict):
        return None
    visibility = saved.get("visibility", "private")
    if not isinstance(visibility, str) or visibility not in VISIBILITIES:
        return None
    for key in ("title", "description", "type", "latency"):
        if key in saved and not isinstance(saved[key], str):
            return None
    for key in ("save_replay", "archive_replay", "cueporch_delivery"):
        if key in saved and type(saved[key]) is not bool:
            return None
    if "dvr_seconds" in saved:
        dvr = saved["dvr_seconds"]
        if dvr is not None and (type(dvr) is not int or not 0 <= dvr <= 14400):
            return None

    result = dict(saved)
    result.setdefault("title", "")
    result.setdefault("description", "")
    result.setdefault("visibility", visibility)
    result.setdefault("save_replay", False)

    if "schedule" in saved:
        schedule = saved["schedule"]
        if not isinstance(schedule, dict):
            return None
        try:
            result["schedule"] = event_schedule.validate(schedule)
        except (TypeError, ValueError):
            return None

    if "setup" in saved:
        setup = saved["setup"]
        if not isinstance(setup, dict):
            return None
        for key in ("chat", "captions", "qa"):
            value = setup.get(key)
            if value is not None:
                if not isinstance(value, dict):
                    return None
                if "enabled" in value and type(value["enabled"]) is not bool:
                    return None
        captions = setup.get("captions")
        if isinstance(captions, dict):
            if "language" in captions and not isinstance(captions["language"], str):
                return None
            vocabulary = captions.get("vocabulary")
            if vocabulary is not None and not isinstance(vocabulary, list):
                return None

    if "embed_policy" in saved:
        embed_policy = saved["embed_policy"]
        if (not isinstance(embed_policy, dict)
                or embed_policy.get("mode") not in EMBED_MODES
                or not isinstance(embed_policy.get("domains", []), list)
                or any(not isinstance(domain, str) for domain in embed_policy.get("domains", []))):
            return None

    if "dvr_seconds" in saved and saved["dvr_seconds"] is None:
        result.pop("dvr_seconds", None)

    if "regional_policy" in saved:
        try:
            result["regional_policy"] = regional_availability.validated(saved["regional_policy"])
        except (TypeError, ValueError, KeyError):
            return None

    if "content_rating" in saved:
        if not isinstance(saved["content_rating"], dict):
            return None
        try:
            result["content_rating"] = content_rating.validate(saved["content_rating"], 422)
        except HTTPException:
            return None
    return result
