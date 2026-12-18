"""Canonical public links and crawler metadata on a configured HTTPS station."""


def origin_url(origin, path):
    return origin + path if origin.startswith("https://") else None


def metadata(
    origin,
    path,
    title,
    description="",
    *,
    image=None,
    upload_date=None,
    embed=None,
    video=None,
    video_type="text/html",
    width=None,
    height=None,
):
    url = origin_url(origin, path)
    if not url:
        return None
    image_url = origin_url(origin, image) if image else None
    embed_url = origin_url(origin, embed) if embed else None
    video_url = origin_url(origin, video) if video else embed_url
    structured = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "url": url,
        "name": title,
    }
    if description:
        structured["description"] = description
    if image_url:
        structured["image"] = image_url
    is_video = bool(image_url and upload_date)
    if is_video:
        structured.update(
            {
                "@type": "VideoObject",
                "thumbnailUrl": image_url,
                "uploadDate": upload_date,
            }
        )
        if video_url:
            structured["embedUrl"] = video_url
        if width:
            structured["width"] = width
        if height:
            structured["height"] = height
    has_video = bool(video_url and (upload_date or is_video))
    return dict(
        url=url,
        title=title,
        description=description,
        image=image_url,
        video=is_video,
        structured=structured,
        video_url=video_url if has_video else None,
        video_type=video_type if has_video else None,
        video_width=width if has_video else None,
        video_height=height if has_video else None,
    )
