"""Exercise timed editor selection, GIF download and reversible cut changes."""

import hashlib
import json
import subprocess
import uuid

import requests
from playwright.sync_api import expect


def fixture(path):
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=256x144:r=24:d=1",
        "-f", "lavfi", "-i", "color=blue:s=256x144:r=24:d=3",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-c:a", "aac", str(path),
    ], check=True)


def check_editing(page, browser, base, auth, collection, master):
    public = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
    with master.open("rb") as stream:
        upload = requests.post(
            base + "/api/library/uploads", headers=auth, timeout=30,
            files={"file": ("Editor colors.mp4", stream, "video/mp4")},
            data=dict(upload_id=str(uuid.uuid4()), privacy=json.dumps(public)),
        )
    upload.raise_for_status()
    uid = upload.json()["id"]
    endpoint = f"{base}/api/library/work/{uid}"
    edit_url = endpoint + "/editing"

    def read(suffix):
        response = requests.get(endpoint + suffix, headers=auth, timeout=12)
        response.raise_for_status()
        return response.json()

    source = read("/editing")
    prior = source["version"]
    assert 3900 <= source["duration"] <= 4100
    assert requests.get(edit_url, timeout=10).status_code == 403
    assert requests.post(edit_url + "/trim", headers=auth, timeout=10,
                         json=dict(version=prior, start=800, end=99999)).status_code == 422
    subtitle = (b"WEBVTT\n\n00:00:00.100 --> 00:00:01.400\nOpening colors\n\n"
                b"00:00:01.200 --> 00:00:02.000\nBlue begins\n\n"
                b"00:00:03.200 --> 00:00:03.800\nEnding outside the cut\n")
    requests.post(endpoint + "/languages", headers=auth, timeout=12, data=dict(language="en", version=prior),
                  files={"track": ("colors.vtt", subtitle, "text/vtt")}).raise_for_status()
    requests.put(endpoint + "/languages", headers=auth, timeout=10,
                 json=dict(language="en", version=prior, generate=False)).raise_for_status()
    prior_chapter = read("/chapters")
    chapter_list = [dict(title="Opening", timecode=0), dict(title="Blue sequence", timecode=2),
                    dict(title="Original end", timecode=3)]
    requests.put(endpoint + "/chapters", headers=auth, timeout=10,
                 json=prior_chapter | {"chapters": chapter_list}).raise_for_status()

    page.goto(f"{base}/operator/videos/{uid}")
    page.get_by_role("link", name="Edit video", exact=True).click()
    expect(page.get_by_role("heading", name="Edit Editor colors")).to_be_visible()
    page.get_by_label("Find in transcript").fill("Blue begins")
    expect(page.locator("#editCues > li")).to_have_count(1)
    page.get_by_role("button", name="Set start", exact=True).click()
    expect(page.get_by_label("Start (seconds)")).to_have_value("1.200")
    page.wait_for_function("document.querySelector('#editPreview').readyState >= 2")
    page.get_by_role("slider", name="Timeline").evaluate(
        "(slider, end) => {slider.value=String(end);slider.dispatchEvent(new Event('input'))}", 2.7)
    page.wait_for_function("Math.abs(document.querySelector('#editPreview').currentTime - 2.7) < .02")
    page.get_by_role("button", name="End at preview time").click()
    expect(page.get_by_label("End (seconds)")).to_have_value("2.700")

    with page.expect_download(timeout=25000) as downloaded:
        page.get_by_role("button", name="Download GIF").click()
    gif = downloaded.value.path().read_bytes()
    assert gif[:6] == b"GIF89a"
    assert int.from_bytes(gif[6:8], "little") == 256
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(downloaded.value.path()), "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-frames:v", "2", "-"],
        capture_output=True, check=True,
    )
    assert len(result.stdout) == 2 * 256 * 144 * 3
    assert all(result.stdout[index + 2] > 200 and result.stdout[index] < 40
               for index in [0, 256 * 144 * 3])
    assert read("/editing")["version"] == prior
    assert read("/email-gifs")["gifs"] == []
    page.get_by_role("button", name="Save GIF for email").click()
    expect(page.locator("#editStatus")).to_have_text("GIF saved for email.", timeout=30000)
    saved = read("/email-gifs")["gifs"]
    assert len(saved) == 1
    gif = saved[0]
    gid, gif_path = gif["id"], gif["path"]
    assert gif_path == f"/email-preview/{uid}/gif/{gid}"
    assert requests.get(endpoint + "/email-gifs", timeout=10).status_code == 403
    assert requests.post(edit_url + "/email-gif", timeout=10,
                         json=dict(version=prior, start=1200, end=1700)).status_code == 403
    assert requests.delete(endpoint + "/email-gifs/" + gid, timeout=10).status_code == 403

    public_gif = requests.get(base + gif_path, timeout=20)
    public_gif.raise_for_status()
    assert public_gif.headers["Content-Type"].startswith("image/gif")
    cache_control = {
        token.strip().lower()
        for token in public_gif.headers.get("Cache-Control", "").split(",")
    }
    assert {"private", "no-store"} <= cache_control
    gif_bytes = public_gif.content
    assert gif_bytes[:6] == b"GIF89a"
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "json", "-"],
        input=gif_bytes, capture_output=True, check=True,
    )
    size = json.loads(probe.stdout)["streams"][0]
    assert (size["width"], size["height"]) == (256, 144)
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-frames:v", "1", "-"],
        input=gif_bytes, capture_output=True, check=True,
    )
    assert len(decoded.stdout) == 256 * 144 * 3
    assert decoded.stdout[2] > 200 and decoded.stdout[0] < 40

    share_context = browser.new_context()
    token = auth["Authorization"].removeprefix("Bearer ")
    share_context.add_init_script(
        f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})"
    )
    share = share_context.new_page()
    try:
        share.goto(f"{base}/operator/videos/{uid}")
        share.wait_for_selector("#emailEmbed", state="visible", timeout=10000)
        share.locator("#emailEmbed summary").click()
        share.wait_for_selector(f"#emailGif option[value='{gid}']", state="attached", timeout=10000)
        share.select_option("#emailGif", gid)
        share.wait_for_selector("#emailEmbedHtml", state="visible", timeout=10000)
        share.wait_for_function(
            "path => document.querySelector('#emailEmbedHtml').value.includes(path)",
            arg=gif_path, timeout=10000,
        )
        assert gif_path in share.locator("#emailEmbedHtml").input_value()
    finally:
        share_context.close()

    for start, end in [(100, 700), (2000, 2600), (3000, 3600)]:
        requests.post(edit_url + "/email-gif", headers=auth, timeout=20,
                      json=dict(version=prior, start=start, end=end)).raise_for_status()
    four = read("/email-gifs")["gifs"]
    assert len(four) == 4
    assert requests.post(edit_url + "/email-gif", headers=auth, timeout=20,
                         json=dict(version=prior, start=500, end=1100)).status_code == 409
    assert [item["id"] for item in read("/email-gifs")["gifs"]] == [item["id"] for item in four]

    doomed = four[1]
    assert requests.delete(endpoint + "/email-gifs/" + doomed["id"], headers=auth,
                           timeout=10).status_code == 204
    assert requests.get(base + doomed["path"], timeout=10).status_code == 404
    assert requests.get(base + gif_path, timeout=10).status_code == 200
    page.get_by_role("button", name="Save as new version").click()
    expect(page.locator("#editStatus")).to_have_text("New version saved.", timeout=30000)
    trimmed = read("/editing")
    assert trimmed["version"] != prior and 1400 <= trimmed["duration"] <= 1600
    assert requests.get(base + gif_path, timeout=10).status_code == 404
    assert requests.get(base + four[2]["path"], timeout=10).status_code == 404
    assert read("/email-gifs")["gifs"] == []
    stale = read("/email-gifs?all_versions=1")["gifs"]
    assert len(stale) == 3
    assert all(item["current"] is False for item in stale)
    assert {item["id"] for item in stale} == {four[0]["id"], four[2]["id"], four[3]["id"]}
    assert all("path" not in item for item in stale)
    created = requests.post(edit_url + "/email-gif", headers=auth, timeout=20,
                            json=dict(version=trimmed["version"], start=100, end=700))
    created.raise_for_status()
    current = read("/email-gifs")["gifs"]
    assert len(current) == 1 and current[0]["id"] == created.json()["id"]
    combined = read("/email-gifs?all_versions=1")["gifs"]
    assert len(combined) == 4
    assert sum(item["current"] is True for item in combined) == 1
    assert requests.post(edit_url + "/email-gif", headers=auth, timeout=20,
                         json=dict(version=trimmed["version"], start=800, end=1400)).status_code == 409
    old = next(item for item in combined if item["current"] is False)
    assert requests.delete(endpoint + "/email-gifs/" + old["id"], headers=auth,
                           timeout=10).status_code == 204
    replacement = requests.post(edit_url + "/email-gif", headers=auth, timeout=20,
                                json=dict(version=trimmed["version"], start=800, end=1400))
    replacement.raise_for_status()
    after = read("/email-gifs?all_versions=1")["gifs"]
    assert len(after) == 4
    assert sum(item["current"] is True for item in after) == 2
    assert len(read("/email-gifs")["gifs"]) == 2
    assert requests.post(edit_url + "/email-gif", headers=auth, timeout=10,
                         json=dict(version=prior, start=100, end=700)).status_code == 409
    assert requests.post(edit_url + "/trim", headers=auth, timeout=10,
                         json=dict(version=prior, start=100, end=1200)).status_code == 409
    cues = read("/languages/en")["cues"]
    assert [(cue["start"], cue["end"], cue["text"]) for cue in cues] == [
        (0, 200, "Opening colors"), (0, 800, "Blue begins"),
    ]
    assert read("/languages")["original_language"] == "en"
    assert read("/chapters")["chapters"] == [chapter_list[0], dict(title="Blue sequence", timecode=1)]
    original = next(item for item in read("/versions") if item["key"] == prior)
    digest = next(f["sha256"] for f in original["video_files"] if f["role"] == "original")
    assert digest == hashlib.sha256(master.read_bytes()).hexdigest()
    assert hashlib.sha256((collection / "objects" / digest).read_bytes()).hexdigest() == digest

    guest = browser.new_context()
    try:
        player = guest.new_page()
        player.goto(f"{base}/watch/work/{uid}")
        video = player.locator("video")
        video.evaluate("""async v => {
          v.muted=true;await v.play();v.pause();v.currentTime=.25;
        }""")
        player.wait_for_function("""() => {
          const video=document.querySelector('video');
          return video.readyState>=2 && !video.seeking && Math.abs(video.currentTime-.25)<.05;
        }""", timeout=10000)
        frame = video.evaluate("""v => {
          const canvas = document.createElement('canvas');
          canvas.width=1;canvas.height=1;
          const context=canvas.getContext('2d');
          context.drawImage(v,Math.floor(v.videoWidth/2),Math.floor(v.videoHeight/2),1,1,0,0,1,1);
          return {width:v.videoWidth,duration:v.duration,pixel:Array.from(context.getImageData(0,0,1,1).data)};
        }""")
        assert frame["width"] == 256 and 1.4 < frame["duration"] < 1.6, frame
        assert frame["pixel"][2] > 200 and frame["pixel"][0] < 40, frame
        requests.post(endpoint + "/versions/restore", headers=auth, timeout=12,
                      json=dict(current=trimmed["version"], restore=prior)).raise_for_status()
        player.reload()
        assert video.evaluate("async v => {v.muted=true;await v.play();return v.videoWidth===256 && v.duration>=3.9}")
        assert read("/languages/en")["cues"][-1]["start"] == 3200
        assert read("/chapters")["chapters"] == chapter_list
    finally:
        guest.close()
    return dict(timeline_and_transcript=True, decoded_gif_frames=2, gif_did_not_change_version=True,
                guest_trimmed_cut_decoded=True, clipped_captions_and_chapters=True,
                earlier_master_digest_unchanged=True, restored_cut_and_captions_played=True,
                rejects_invalid_and_stale_ranges=True)
