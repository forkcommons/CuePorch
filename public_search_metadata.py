"""Canonical public links and crawler metadata on a configured HTTPS station."""


def origin_url(origin, path):
    return origin + path if origin.startswith("https://") else None


def metadata(origin, path, title, description="", *, image=None, upload_date=None, embed=None):
    url = origin_url(origin, path)
    if not url:
        return None
    image_url = origin_url(origin, image) if image else None
    structured = {"@context": "https://schema.org", "@type": "WebPage", "url": url, "name": title}
    if description:
        structured["description"] = description
    if image_url:
        structured["image"] = image_url
    video = bool(image_url and upload_date)
    if video:
        structured.update({"@type": "VideoObject", "thumbnailUrl": image_url, "uploadDate": upload_date})
        if embed:
            structured["embedUrl"] = origin_url(origin, embed)
    return dict(url=url, title=title, description=description, image=image_url, video=video, structured=structured)
