"""Verify the public search surface against the current publication and rights settings."""

from contextlib import ExitStack
import json
import re
from secrets import token_urlsafe
from uuid import uuid4
from xml.etree import ElementTree as xml

from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media


def test_crawler_metadata_tracks_publication_and_indexing(tmp_path, monkeypatch):
    origin = "https://watch.example.test"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.2")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = token_urlsafe(32)
    app = create_app(tmp_path, tmp_path / "station.sqlite", operator, "station")
    admin, crawler = app.test_client(), app.test_client()
    staff = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1", "Origin": origin}

    def change(method, path, body=None, form=None):
        response = admin.open(path, method=method, json=body, data=form, headers=staff, base_url=origin,
                              content_type="multipart/form-data" if form is not None else None)
        assert response.status_code < 300, response.get_data(as_text=True)
        return response.json

    def sitemap():
        response = crawler.get("/sitemap.xml", base_url=origin)
        assert response.mimetype == "application/xml"
        assert response.cache_control.no_store
        return {loc.text for loc in xml.fromstring(response.data).findall(".//{*}loc")}

    def metadata(path, **kwargs):
        response = crawler.get(path, base_url=origin, **kwargs)
        assert response.status_code == 200
        markup = response.get_data(as_text=True)
        data = re.search(r'<script type="application/ld\+json">(.*?)</script>', markup)[1]
        return markup, json.loads(data)

    def excluded(path, **kwargs):
        response = crawler.get(path, base_url=origin, **kwargs)
        assert response.status_code == 200
        assert "noindex" in response.headers["X-Robots-Tag"]
        assert b'rel="canonical"' not in response.data and b'application/ld+json' not in response.data

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        rules = crawler.get("/robots.txt", base_url="https://untrusted.example.test").get_data(as_text=True)
        assert f"Sitemap: {origin}/sitemap.xml" in rules and "untrusted" not in rules
        _, catalog = metadata("/")
        assert catalog["url"] in sitemap()
        assert sitemap() >= {origin + "/watch/" + section for section in ("picks", "categories", "channels")}
        excluded("/watch?q=summer")

        brand = change("GET", "/api/team/settings")
        change("PUT", "/api/team/settings", form={
            "name": "Station", "accent": brand["accent"], "revision": brand["revision"],
            "privacy": "https://policies.example.test/privacy", "terms": "https://policies.example.test/terms",
        })
        for path in ("/team", "/team/settings"):
            team_html = crawler.get(path, base_url=origin).get_data(as_text=True)
            for section in ("picks", "categories", "channels"):
                assert f'href="/watch/{section}"' in team_html
            assert 'href="https://policies.example.test/privacy"' in team_html
            assert 'href="https://policies.example.test/terms"' in team_html

        title = "Summer at the station"
        clip = tmp_path / "clip.mp4"
        generated = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x72",
                               "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], timeout=15)
        assert generated.returncode == 0, generated.stderr.decode(errors="replace")
        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
        with clip.open("rb") as video:
            upload = change("POST", "/api/library/uploads", form={
                "file": (video, title + ".mp4"), "upload_id": str(uuid4()), "privacy": json.dumps(privacy),
            })
        uid = upload["id"]
        api_work, watch, embed = f"/api/library/work/{uid}", f"/watch/work/{uid}", f"/embed/work/{uid}"
        details = change("GET", api_work + "/details")
        description = "On stage </script><script>fixture</script>"
        change("PUT", api_work + "/details", details | {"description": description})
        media = change("GET", api_work)["files"][0]["sha256"]
        change("POST", api_work + "/thumbnail", {"seconds": 0, "media": media})
        markup, video = metadata(watch + "?start=1")
        assert f'rel="canonical" href="{origin + watch}"' in markup
        assert 'property="og:title"' in markup and description not in markup
        assert 'data-share-open="shareDialog"' in markup and 'data-share-dialog' in markup
        for destination in ("email", "bluesky", "threads", "pinterest", "reddit", "whatsapp", "sms"):
            assert f'data-share-destination="{destination}"' in markup
        assert "bsky.app/intent/compose?text=" in markup
        assert "wa.me/?text=" in markup
        assert "mailto:?subject=" in markup
        for code, label in (("es", "Informar de un problema"), ("ja", "問題を報告"), ("fr", "Signaler un problème")):
            translated = crawler.get(watch, base_url=origin, headers={"Accept-Language": code}).get_data(as_text=True)
            assert f'<html lang="{code}">' in translated and label in translated
        spanish = crawler.get(watch, base_url=origin, headers={"Accept-Language": "es"}).get_data(as_text=True)
        assert "Correo electrónico" in spanish and "Compartir vídeo" in spanish
        assert video["@type"] == "VideoObject" and video["name"] == title and video["description"] == description
        assert video["embedUrl"] == origin + embed
        assert crawler.get(video["thumbnailUrl"]).mimetype.startswith("image/")
        assert origin + watch in sitemap()
        excluded(embed, headers={"Sec-Fetch-Dest": "iframe"})

        registration = change("GET", api_work + "/registration")
        change("PUT", api_work + "/registration",
               registration | {"settings": registration["settings"] | {"enabled": True}})
        excluded(watch)
        assert origin + watch not in sitemap()
        registration = change("GET", api_work + "/registration")
        change("PUT", api_work + "/registration",
               registration | {"settings": registration["settings"] | {"enabled": False}})

        change("PUT", api_work + "/regions", {"mode": "allow", "areas": ["US-CO"]})
        assert crawler.get(watch, base_url=origin).status_code == 404
        excluded(watch, environ_overrides={"REMOTE_ADDR": "127.0.0.2", "HTTP_X_CUEPORCH_REGION": "US-CO"})
        assert origin + watch not in sitemap()
        change("PUT", api_work + "/regions", {"mode": "anywhere", "areas": []})
        assert origin + watch in sitemap()
        change("PUT", api_work + "/privacy", privacy | {"visibility": "private"})
        assert crawler.get(watch, base_url=origin).status_code == 404
        assert origin + watch not in sitemap()
        assert crawler.get(video["thumbnailUrl"]).status_code == 404

        showcase = change("POST", "/api/showcases")
        showcase_api = "/api/showcases/" + showcase["id"]
        showcase = change("PUT", showcase_api, {
            "slug": "summer-channel", "revision": showcase["revision"],
            "settings": showcase["settings"] | {"visibility": "public", "channel_listed": True,
                                                "title": title, "seo_title": "Summer screenings",
                                                "channel_category": "Performance"},
        })
        channel = "/channels/summer-channel"
        excluded(channel)
        assert origin + channel not in sitemap()
        change("PUT", showcase_api, {"slug": "summer-channel", "revision": showcase["revision"],
                                     "settings": showcase["settings"] | {"indexable": True}})
        _, indexed_channel = metadata(channel)
        assert indexed_channel["name"] == "Summer screenings" and indexed_channel["url"] == origin + channel
        assert origin + channel in sitemap() and origin + showcase["watch"] not in sitemap()
        channel_catalog, _ = metadata("/watch/channels")
        assert f'href="{channel}"' in channel_catalog

        original_urls = sitemap()
        monkeypatch.setattr("library_discovery.SITEMAP_LIMIT", 4)
        pages = sitemap()
        assert pages == {origin + "/sitemap-1.xml", origin + "/sitemap-2.xml"}
        paged_urls = set()
        for page in pages:
            document = xml.fromstring(crawler.get(page).data)
            paged_urls.update(loc.text for loc in document.findall(".//{*}loc"))
        assert paged_urls == original_urls
