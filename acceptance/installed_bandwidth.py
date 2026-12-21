"""Compare the installed aggregate bandwidth report to actual HTTP response bodies."""

import csv
from datetime import datetime, timezone
from html import unescape
from io import StringIO
import re
import time

import requests
from playwright.sync_api import expect

from installed_file_links import prepare_links


def bandwidth(base, auth, item, **overrides):
    response = requests.post(base + "/api/analytics/bandwidth-report", headers=auth, timeout=10,
                             json={"videos": [item]} | overrides)
    response.raise_for_status()
    return response.json()


def check_cloudfront_import(page, base, auth, uid):
    links = prepare_links(page, base, uid, auth)
    path = links["files"][0]["play"]
    page.get_by_role("button", name="Revoke file links").click()
    expect(page.locator("#fileLinkStatus")).to_have_text("Video file links revoked.")
    assert requests.get(base + path, timeout=10).status_code == 404
    endpoint = base + "/api/analytics/cloudfront-import"
    origin_bytes = bandwidth(base, auth, uid)["totals"]["total_bytes"]
    day = datetime.now(timezone.utc).date().isoformat()
    columns = "#Fields: date cs-method cs(Host) cs-uri-stem sc-status sc-bytes x-edge-request-id cs(Cookie)"
    first = f"{day}\tGET\tcdn.example\t{path}\t206\t342\trequest-one\tprivate-fixture-cookie"
    second = f"{day}\tGET\tcdn.example\t{path}\t200\t124\trequest-two\tprivate-fixture-cookie"
    ignored = f"{day}\tHEAD\tcdn.example\t{path}\t200\t91\tignored-head\tprivate-fixture-cookie"
    assert requests.post(endpoint, timeout=10, json={"log": columns}).status_code == 403
    invalid = second.replace("\t124\t", "\t-1\t")
    malformed = requests.post(endpoint, headers=auth, timeout=10, json={"log": "\n".join((columns, first, invalid))})
    assert malformed.status_code == 422
    assert bandwidth(base, auth, uid, bandwidth_source="cloudfront")["totals"]["total_bytes"] == 0

    page.goto(f"{base}/operator/analytics?video={uid}")
    page.get_by_label("Report type").select_option("bandwidth")
    page.get_by_label("Bandwidth source").select_option("cloudfront")
    page.get_by_text("Import CloudFront delivery log", exact=True).click()
    page.locator("#cdnLogFile").set_input_files({
        "name": "edge.log", "mimeType": "text/plain",
        "buffer": "\n".join((columns, first, first, second, ignored)).encode(),
    })
    page.get_by_role("button", name="Import delivery log").click()
    expect(page.locator("#cdnLogStatus")).to_have_text("2 new requests, 1 duplicates, 1 skipped.")
    page.get_by_label("Bandwidth by").select_option("video")
    page.get_by_role("button", name="Apply filters").click()
    expect(page.locator("#bandwidthRows")).to_contain_text("Bandwidth fixture")
    with page.expect_download() as exported:
        page.get_by_role("button", name="Download CSV").click()
    contents = exported.value.path().read_text(encoding="utf-8")
    rows = list(csv.DictReader(StringIO(contents)))
    assert [(row["content_id"], row["total_bytes"]) for row in rows] == [("", "466"), (uid, "466")]
    assert "private-fixture-cookie" not in contents and "request-one" not in contents
    assert bandwidth(base, auth, uid)["totals"]["total_bytes"] == origin_bytes
    return dict(revoked_links_reconciled=True, atomic_invalid_log=True, viewer_identifiers_excluded=True,
                origin_bytes_preserved=True, cloudfront_bytes=466)


def check_bandwidth(page, base, auth, uid):
    endpoint = base + "/api/analytics/bandwidth-report"
    assert requests.post(endpoint, json={}, timeout=10).status_code == 403
    title = "Bandwidth fixture"
    referrer = "https://programs.example.org"

    def player_links(path, headers):
        html = requests.get(base + path, headers=headers, timeout=10)
        html.raise_for_status()
        playback = re.search(r'<video\b[^>]*\bsrc="([^"]+)"', html.text).group(1)
        download_tag = re.search(r'<a\b[^>]*\bdata-audio-download\b[^>]*>', html.text).group(0)
        download = re.search(r'\bhref="([^"]+)"', download_tag).group(1)
        return base + unescape(playback), base + unescape(download)

    media, attachment = player_links(f"/watch/work/{uid}", {"Referer": referrer + "/screening", "User-Agent": "Mozilla/5.0 (Windows)"})
    assert bandwidth(base, auth, uid)["totals"]["total_bytes"] == 0
    head = requests.head(media, timeout=10)
    head.raise_for_status()
    size = int(head.headers["Content-Length"])
    assert size > 100
    assert requests.get(media, headers={"Range": f"bytes={size}-"}, timeout=10).status_code == 416
    part = requests.get(media, headers={"Range": "bytes=20-99"}, timeout=10)
    assert part.status_code == 206 and len(part.content) == 80
    download = requests.get(attachment, timeout=10)
    assert download.status_code == 200 and len(download.content) == size
    assert download.headers.get("Content-Disposition", "").startswith("attachment")
    assert part.content == download.content[20:100]

    expected = size + 80
    deadline = time.monotonic() + 10
    result = bandwidth(base, auth, uid, bandwidth_group="video")
    while result["totals"]["total_bytes"] < expected and time.monotonic() < deadline:
        time.sleep(.15)
        result = bandwidth(base, auth, uid, bandwidth_group="video")
    totals = {"live_bytes": 0, "vod_bytes": expected, "total_bytes": expected}
    assert result["totals"] == totals, result
    assert result["rows"] == [totals | {"item": uid, "video": uid, "label": title}]
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    assert bandwidth(base, auth, uid)["rows"] == [totals | {"item": None, "video": None, "label": month}]
    assert bandwidth(base, auth, uid, **{"from": "2000-01-01", "to": "2000-01-01"})["totals"]["total_bytes"] == 0

    page.goto(f"{base}/operator/analytics?video={uid}")
    page.get_by_label("Report type").select_option("bandwidth")
    expect(page.locator("#bandwidthReport")).to_be_visible()
    expect(page.locator("#bandwidthRows")).to_contain_text(month)
    page.get_by_label("Bandwidth by").select_option("video")
    page.get_by_role("button", name="Apply filters").click()
    expect(page.locator("#bandwidthRows")).to_contain_text(title)
    with page.expect_download() as downloaded:
        page.get_by_role("button", name="Download CSV").click()
    assert downloaded.value.suggested_filename == "cueporch-bandwidth-report.csv"
    rows = list(csv.DictReader(StringIO(downloaded.value.path().read_text(encoding="utf-8"))))
    assert [(row["content_id"], row["live_bytes"], row["on_demand_bytes"], row["total_bytes"]) for row in rows] == [
        ("", "0", str(expected), str(expected)), (uid, "0", str(expected), str(expected)),
    ]

    def video_report(**options):
        response = requests.post(base + "/api/analytics/video-report", headers=auth, timeout=10,
                                 json={"videos": [uid]} | options)
        response.raise_for_status()
        return response.json()

    after_full = video_report()["totals"]
    assert after_full["downloads"] == 1 and after_full["impressions"] == after_full["views"] == 0, after_full
    assert requests.head(attachment, timeout=10).status_code == 200
    for byte_range, status in (("bytes=50-99", 206), (f"bytes={size}-", 416), ("bytes=0-99", 206)):
        assert requests.get(attachment, headers={"Range": byte_range}, timeout=10).status_code == status
    assert requests.get(attachment, headers={"DNT": "1"}, timeout=10).status_code == 200
    _, quiet_download = player_links(f"/embed/work/{uid}?dnt=1", {"Sec-Fetch-Dest": "iframe", "Referer": referrer})
    assert requests.get(quiet_download, timeout=10).status_code == 200
    assert video_report(surface="embed")["totals"]["downloads"] == 0
    _, measured_download = player_links(f"/embed/work/{uid}", {"Sec-Fetch-Dest": "iframe", "Referer": referrer})
    assert requests.get(measured_download, timeout=10).status_code == 200
    assert video_report(surface="embed")["totals"]["downloads"] == 1
    filtered = video_report(group="source", surface="watch", source=referrer, device="Desktop", region="Unknown")
    assert filtered["totals"]["downloads"] == 2 and filtered["totals"]["impressions"] == 0
    assert [(row["category"], row["downloads"]) for row in filtered["rows"]] == [(referrer, 2)]
    assert filtered["overview"][0]["downloads"] == 2
    assert video_report()["totals"]["downloads"] == 3

    page.get_by_label("Report type").select_option("video")
    expect(page.locator("#reportColumns")).to_contain_text("Downloads")
    expect(page.locator("#reportRows")).to_contain_text(title)
    expect(page.locator("#reportTop")).to_be_hidden()
    with page.expect_download() as downloaded:
        page.get_by_role("button", name="Download CSV").click()
    video_rows = list(csv.DictReader(StringIO(downloaded.value.path().read_text(encoding="utf-8"))))
    assert [(row["video_id"], row["downloads"], row["impressions"]) for row in video_rows] == [(uid, "3", "0")]
    edge = check_cloudfront_import(page, base, auth, uid)
    return dict(ranged_get_bytes=80, download_bytes=size, on_demand_bytes=expected,
                head_and_invalid_range_excluded=True, utc_month_content_and_csv=True,
                authorized_downloads=3, downloads_by_surface={"watch": 2, "embed": 1},
                playback_and_opt_out_requests_excluded=True, filtered_video_download_csv=True, cloudfront=edge)
