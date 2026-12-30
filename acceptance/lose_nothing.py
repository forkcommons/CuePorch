"""Judge the GOAL.md promise "lose nothing": move a Vimeo library and count what arrived.

The judge keeps two ledgers. It reads the source ledger from the Vimeo API itself, with
no CuePorch code, and hashes every file the API offers. It reads the destination ledger
from the installed public CuePorch release after the move. Then it sorts every source
item into one of three piles:

  arrived      the same bytes (or the same record) are in CuePorch; media bytes are read back and hashed
  lost         Vimeo offered it and CuePorch does not hold it
  not offered  the Vimeo API did not give it out, so the owner must export it by hand

Exit codes: 0 PASS (nothing lost), 1 FAIL, 2 NOT CLEAN (CuePorch is already installed).
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import first_video_walk as walk_judge

VIMEO = "https://api.vimeo.com"
NOT_COUNTED = [
    "descriptions, tags, categories, licences and content ratings",
    "the account profile, uploader names, dates and 360 projection settings",
    "unlisted links and review status",
    "the order of showcase members, and extra members that CuePorch may add",
    "privacy and embed settings",
    "thumbnails and chapter pictures",
    "folders, channels and groups",
    "viewer comments and review links",
    "previous versions and alternate audio",
    "live event settings, Event Series, forms, analytics and team roster (a live event recording that Vimeo gives out is counted as a video)",
    "chapters and credits",
    "allowed embed domains, and showcase descriptions, logos and styles",
    "smaller viewing copies that Vimeo offers next to the best file",
    "the stored bytes of caption files (CuePorch serves only originals and viewing copies for download; captions are compared with the hash that CuePorch recorded)",
]
LIMITS = [
    "Setup ran silent and the app started headless with a temporary data folder.",
    "Windows x64 only.",
] + ["Not counted yet: " + item + "." for item in NOT_COUNTED]


class Vimeo:
    """Read a Vimeo account with plain HTTP. No CuePorch code is used here on purpose."""

    def __init__(self, base, token=None):
        self.base = base.rstrip("/")
        self.headers = {"Accept": "application/vnd.vimeo.*+json;version=3.4", "User-Agent": "cueporch-lose-nothing"}
        self.unreadable = []
        self.hashes = {}
        if token:
            self.headers["Authorization"] = "Bearer " + token

    def get(self, path):
        url = path if path.startswith("http") else self.base + path
        with urllib.request.urlopen(urllib.request.Request(url, headers=self.headers), timeout=60) as response:
            return json.load(response)

    def pages(self, path, refused=None):
        """Yield every row of a paged listing. A listing that cannot be read is written down, never ignored.

        refused: the list that takes a 403 or 404. Default: the list that makes the judge fail.
        """
        joiner = "&" if "?" in path else "?"
        following = path + joiner + "per_page=100"
        total, rows = None, 0
        while following:
            try:
                body = self.get(following)
            except urllib.error.HTTPError as error:
                if error.code in (403, 404):
                    (self.unreadable if refused is None else refused).append(
                        f"{following.split('?', 1)[0]} (HTTP {error.code})")
                    return
                raise
            if total is None:
                total = body.get("total")
            rows += len(body.get("data", []))
            yield from body.get("data", [])
            following = (body.get("paging") or {}).get("next")
        if isinstance(total, int) and rows != total:  # a listing that stops early must not shrink the count
            self.unreadable.append(f"{path} (gave {rows} of {total} rows)")

    def digest(self, link):
        """Hash a file straight from the source. The media link needs no API headers."""
        sha, size = hashlib.sha256(), 0
        request = urllib.request.Request(link, headers={"User-Agent": self.headers["User-Agent"]})
        with urllib.request.urlopen(request, timeout=120) as response:
            for block in iter(lambda: response.read(1 << 20), b""):
                sha.update(block)
                size += len(block)
        self.hashes[link] = sha.hexdigest()
        return sha.hexdigest(), size


STREAMS = ("application/x-mpegurl", "application/vnd.apple.mpegurl", "application/dash+xml", "audio/mp4")


def is_original(item):
    return item.get("quality") in ("source", "original") or item.get("rendition") == "source"


def source_ledger(vimeo):
    account = vimeo.get("/me")["uri"]
    videos, outside, notes = [], [], []

    def add(video, found_in=None):
        number = video["uri"].rsplit("/", 1)[1]
        play = video.get("play") or {}
        offered = (video.get("download") or []) + (video.get("files") or []) + (play.get("progressive") or [])
        files = [f for f in offered if f.get("link") and f.get("quality") not in ("hls", "dash", "audio")
                 and f.get("rendition") not in ("adaptive", "audio") and (f.get("type") or "").lower() not in STREAMS]
        best = max(files, key=lambda f: (is_original(f), f.get("height") or 0, f.get("size") or 0), default=None)
        videos.append(dict(
            id=number, title=video.get("name"), duration=video.get("duration"), best=best, found_in=found_in,
            stream_only=not files and any((play.get(kind) or {}).get("link") for kind in ("hls", "dash")),
            captions=[t for t in vimeo.pages(video["uri"] + "/texttracks") if t.get("link")],
        ))

    for video in vimeo.pages("/me/videos"):
        add(video)
    # A live event can hold a recording that is not in the video list. CuePorch moves it, so the judge counts it.
    refused, listed = [], {video["id"] for video in videos}
    for event in vimeo.pages(account + "/live_events", refused):
        for recording in event.get("recordings") or []:
            uri = recording.get("uri") if isinstance(recording, dict) else None
            number = uri.rsplit("/", 1)[1] if isinstance(uri, str) else None
            if not number or number in listed:
                continue
            listed.add(number)
            label = f"live event recording {number} ({recording.get('title')})"
            try:
                video = vimeo.get("/videos/" + number)
            except urllib.error.HTTPError as error:
                if error.code not in (401, 403, 404):
                    raise
                outside.append(f"{label}: Vimeo returned HTTP {error.code} for the video")
                continue
            if (video.get("user") or {}).get("uri") != account or video.get("uri") != "/videos/" + number:
                outside.append(f"{label}: Vimeo does not confirm that it belongs to this account")
            else:
                add(video, "a live event")
    notes += [f"live events could not be listed: {line}. Recordings that are only in a live event are not counted."
              for line in refused]
    showcases = []
    for album in vimeo.pages(account + "/albums"):
        members = [m["uri"].rsplit("/", 1)[1] for m in vimeo.pages(album["uri"] + "/videos")]
        showcases.append(dict(id=album["uri"].rsplit("/", 1)[1], title=album.get("name"), members=members))
    return dict(account=account, videos=videos, showcases=showcases, outside=outside, notes=notes)


def move_in_browser(desktop, key):
    """Follow the manual's Vimeo path: setup, operator console, preview, transfer privately."""
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel=os.getenv("CUEPORCH_BROWSER_CHANNEL", "msedge"))
        try:
            page = browser.new_page()
            page.goto(desktop)
            page.get_by_label("Institution name").fill("Lose nothing")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_contain_text("Setup saved.", timeout=60000)
            page.get_by_role("link", name="Open operator console").click()
            page.wait_for_url("**/operator")
            page.get_by_role("main").get_by_role("link", name="Move from Vimeo", exact=True).click()
            page.wait_for_function("typeof document.querySelector('#inventory')?.onclick === 'function'")
            page.locator("#key").fill(key())
            page.get_by_role("button", name="Preview transfer").click()
            page.wait_for_function("/^(inventoried|failed)/.test(document.getElementById('status').textContent)",
                                   timeout=600000)
            status = page.locator("#status").inner_text()
            if not status.startswith("inventoried"):
                raise RuntimeError("Preview transfer did not finish: " + status[:200])
            page.get_by_role("button", name="Transfer privately").click()
            page.wait_for_function("/^(transferred|failed|rejected)/.test(document.getElementById('status').textContent)",
                                   timeout=3600000)
            status = page.locator("#status").inner_text()
            if not status.startswith("transferred"):
                raise RuntimeError("Transfer privately did not finish: " + status[:200])
        finally:
            browser.close()


def destination_ledger(base, key):
    """Read what CuePorch holds. Returns the ledger and a function that hashes a stored file's real bytes."""
    auth = {"Authorization": "Bearer " + key}

    def read(path):
        with urllib.request.urlopen(urllib.request.Request(base + path, headers=auth), timeout=60) as response:
            return json.load(response)

    def stored(work, digest):
        """Download the file from CuePorch and hash the bytes. None means CuePorch could not serve it."""
        request = urllib.request.Request(base + f"/api/library/work/{work}/ticket", method="POST",
                                         data=json.dumps({"sha256": digest}).encode(),
                                         headers=dict(auth, **{"Content-Type": "application/json"}))
        sha = hashlib.sha256()
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                ticket = json.load(response)["download"]
            with urllib.request.urlopen(base + ticket, timeout=300) as response:
                for block in iter(lambda: response.read(1 << 20), b""):
                    sha.update(block)
        except (urllib.error.URLError, KeyError, ValueError):
            return None
        return sha.hexdigest()

    works = {}
    for row in read("/api/library"):
        match = re.fullmatch(r"https://vimeo\.com/([0-9]+)(?:/[a-zA-Z0-9]+)?/?", row.get("source") or "")
        if row.get("vimeo_source") and match:
            detail = read("/api/library/work/" + row["id"])
            works[match.group(1)] = dict(
                work=row["id"], title=detail.get("source_title"), duration=row.get("duration_seconds"),
                says=detail.get("disposition"), files=detail.get("files", []))
    real = {row["id"]: row.get("settings") or {} for row in read("/api/showcases")}
    showcases = {}
    for claim in read("/api/migration").get("showcases", []):
        settings = real.get(claim.get("target"))
        if settings is not None:  # only a showcase that really exists in CuePorch counts
            showcases[str(claim.get("source_id"))] = dict(title=settings.get("title"), members=settings.get("videos") or [])
    return dict(works=works, showcases=showcases), stored


def reconcile(vimeo, source, destination, stored):
    """Sort every source item into arrived, lost or not offered. Returns the three piles and notes."""
    arrived, lost, not_offered, notes = [], [], list(source["outside"]), list(source["notes"])
    own_videos = {video["id"] for video in source["videos"]}

    def held(work, role):
        return [f["sha256"] for f in work["files"] if f.get("role") == role]

    for video in source["videos"]:
        label = f"video {video['id']} ({video['title']})"
        work = destination["works"].get(video["id"])
        if not work:
            lost.append(label + ": no library record")
            continue
        arrived.append(label + ": record")
        if work["title"] != video["title"]:
            lost.append(f"{label}: title is now {work['title']!r}")
        if video["duration"] is not None and (work["duration"] is None or abs(video["duration"] - work["duration"]) > 1):
            lost.append(f"{label}: duration {video['duration']}s is now {work['duration']}")
        best = video["best"]
        if best:
            role, kind = ("original", "original file") if is_original(best) else ("playback", "best viewing copy")
            digest = vimeo.digest(best["link"])[0]
            if digest not in held(work, role):
                lost.append(f"{label}: {kind} (CuePorch does not record these bytes)")
            elif stored(work["work"], digest) != digest:
                lost.append(f"{label}: {kind} (recorded, but the stored file is missing or damaged)")
            else:
                arrived.append(f"{label}: {kind}, byte for byte")
            if role == "playback":
                not_offered.append(f"{label}: original file (Vimeo offers viewing copies only; CuePorch says {work['says']!r})")
        elif video["stream_only"]:
            copies = held(work, "playback")
            if copies and stored(work["work"], copies[0]) == copies[0]:
                arrived.append(label + ": viewing copy rebuilt from Vimeo's stream")
                notes.append(label + ": Vimeo offers a stream only, so the rebuilt copy cannot be compared byte for byte")
            else:
                lost.append(label + ": viewing copy from Vimeo's stream")
            not_offered.append(f"{label}: original file (Vimeo offers a stream only; CuePorch says {work['says']!r})")
        else:
            not_offered.append(f"{label}: any media file (CuePorch says {work['says']!r})")
        captions = held(work, "caption")
        for track in video["captions"]:
            name = f"{label}: caption {track.get('language') or track.get('name') or '?'}"
            digest = vimeo.digest(track["link"])[0]
            if digest in captions:
                captions.remove(digest)  # one stored file answers for one source track only
                arrived.append(name + ", same recorded hash")
            else:
                lost.append(name + " (CuePorch does not record these bytes)")

    for showcase in source["showcases"]:
        label = f"showcase {showcase['id']} ({showcase['title']})"
        real = destination["showcases"].get(showcase["id"])
        if not real:
            lost.append(label + ": no showcase exists in CuePorch")
            continue
        arrived.append(label + ": record")
        if real["title"] != showcase["title"]:
            lost.append(f"{label}: title is now {real['title']!r}")
        for member in showcase["members"]:
            work = destination["works"].get(member)
            if member not in own_videos:
                not_offered.append(f"{label}: member video {member} is not in this account's video list")
            elif work and work["work"] in real["members"]:
                arrived.append(f"{label}: member video {member}")
            else:
                lost.append(f"{label}: member video {member}")
    return arrived, lost, not_offered, notes


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", help="Release to judge. Default: this checkout's release identity.")
    p.add_argument("--expect-sha256", help="Reviewed Setup hash. The judge stops if the download differs.")
    p.add_argument("--real-vimeo", action="store_true",
                   help="Move a real account. Needs --token-env. Default: the account-free rehearsal source.")
    p.add_argument("--token-env", default="VIMEO_ACCESS_TOKEN",
                   help="Name of the environment variable that holds the Vimeo token. The token is never printed.")
    p.add_argument("--library", choices=("full", "basic"), default="full",
                   help="Rehearsal source size. full: the large synthetic library (it also holds some denied and "
                        "broken items, as a real account does) plus --extra-videos records. basic: 3 videos.")
    p.add_argument("--extra-videos", type=int, default=250,
                   help="Extra videos in the full rehearsal library, each with its own original file, to exercise "
                        "paging and many media files.")
    p.add_argument("--report", type=Path, default=Path("lose-nothing.json"))
    p.add_argument("--keep", action="store_true", help="Do not uninstall afterwards.")
    args = p.parse_args()
    if args.extra_videos < 0:
        p.error("--extra-videos must be 0 or more")
    if platform.system() != "Windows" or platform.machine().lower() not in ("amd64", "x86_64"):
        p.error("This judge supports Windows x64 only.")
    token = os.environ.get(args.token_env) if args.real_vimeo else None
    if args.real_vimeo and not token:
        p.error(f"--real-vimeo needs the token in the environment variable {args.token_env}.")
    version = args.version or subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "packaging/release_identity.py")],
        capture_output=True, text=True, check=True).stdout.strip()
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs/ForkCommons/CuePorch"
    if args.real_vimeo:
        origin, limits = "real Vimeo account", LIMITS
    else:
        size = f"full, {args.extra_videos} extra videos with files" if args.library == "full" else "basic"
        origin = f"account-free rehearsal source ({size})"
        limits = LIMITS + [
            "The rehearsal files are the same 4-second clip with a small mark, served from this PC. Large files, "
            "slow or broken links, rate limits, other formats and a full disk are not tested."]
        if args.library == "basic":
            limits.append("The basic rehearsal source serves the same bytes for both of its video files, so a file "
                          "stored under the wrong video is not caught.")
    report = dict(version=version, source=origin, limits=limits, verdict="FAIL")

    def finish(code):
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        print(json.dumps(report, indent=2))
        print(report["verdict"])
        return code

    found = str(app) if app.exists() else walk_judge.registered_install()
    if found:
        report.update(verdict="NOT CLEAN", reason=f"CuePorch is already here ({found}). Use a PC without CuePorch.")
        return finish(2)

    work = Path(tempfile.mkdtemp(prefix="cueporch-walk-"))
    home = work / "library"
    name = f"CuePorch-{version}-Windows-x64-Setup.exe"
    setup, sums = work / name, work / "SHA256SUMS.txt"
    process = desktop = rehearsal = None
    installed = False
    try:
        walk_judge.fetch(f"{walk_judge.RELEASES}/v{version}/SHA256SUMS.txt", sums)
        walk_judge.fetch(f"{walk_judge.RELEASES}/v{version}/{name}", setup)
        actual = walk_judge.sha256(setup)
        report["setup_sha256"] = actual
        if actual != walk_judge.published_hash(sums, name):
            raise RuntimeError("The download does not match the published SHA256SUMS.txt")
        if args.expect_sha256 and actual != args.expect_sha256.lower():
            raise RuntimeError("The download does not match the reviewed --expect-sha256 value")
        signed = walk_judge.signature(setup)
        if signed["status"] != "Valid" or signed["subject"].split(",", 1)[0] != walk_judge.SIGNER or not signed["timestamped"]:
            raise RuntimeError("Setup has no valid timestamped signature from " + walk_judge.SIGNER)

        environment = dict(os.environ)
        if args.real_vimeo:
            api = VIMEO
            environment["VIMEO_ACCESS_TOKEN"] = token
        else:
            import imageio_ffmpeg
            from demo_source import build_server

            tools = work / "tools"
            tools.mkdir()
            shutil.copy(imageio_ffmpeg.get_ffmpeg_exe(), tools / "ffmpeg.exe")
            os.environ["PATH"] = str(tools) + os.pathsep + os.environ["PATH"]
            full = args.library == "full"
            rehearsal = build_server(work / "fixture", version_fixture=full, audio_fixture=full,
                                     distinct_media=full)
            if full:  # the large library; the failure injectors (denied_*, event_reject_*) stay off
                for part in ("folder_fixture", "channel_fixture", "group_fixture", "viewer_comments_fixture",
                             "profile_fixture", "catalog_fixture", "chapter_picture_fixture", "live_event_fixture"):
                    setattr(rehearsal, part, True)
                rehearsal.privacy_fixture = "initial"
                rehearsal.privacy_domain = "station.example"
                rehearsal.extra_inventory_count = args.extra_videos
                rehearsal.extra_inventory_media = True  # each extra record offers its own original file
            threading.Thread(target=rehearsal.serve_forever, daemon=True).start()
            api = f"http://127.0.0.1:{rehearsal.server_port}"
            environment["CUEPORCH_SIMULATOR"] = api
        vimeo = Vimeo(api, token or "cueporch-fixture")  # the rehearsal source has one fixed login
        source = source_ledger(vimeo)
        report["source_counts"] = dict(
            videos=len(source["videos"]), showcases=len(source["showcases"]),
            captions=sum(len(v["captions"]) for v in source["videos"]),
            videos_with_original=sum(bool(v["best"] and is_original(v["best"])) for v in source["videos"]),
            videos_with_viewing_copy_only=sum(bool(v["best"] and not is_original(v["best"])) for v in source["videos"]),
            videos_with_stream_only=sum(bool(v["stream_only"]) for v in source["videos"]),
            videos_with_no_file=sum(not v["best"] and not v["stream_only"] for v in source["videos"]),
            videos_found_only_in_a_live_event=sum(bool(v["found_in"]) for v in source["videos"]))

        installed = True
        installer = subprocess.Popen([str(setup), *walk_judge.QUIET])
        try:
            if installer.wait(timeout=600) != 0:
                raise RuntimeError(f"Setup exited with code {installer.returncode}")
        except subprocess.TimeoutExpired:
            walk_judge.kill_tree(installer)
            raise RuntimeError("Setup did not finish in 600 seconds")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        environment["CUEPORCH_DESKTOP_PORT"] = str(port)
        process = subprocess.Popen([str(app / "CuePorch.exe"), "--data", str(home), "--headless"], env=environment)
        desktop = walk_judge.wait_for_desktop(process, home)
        base = desktop.split("/desktop", 1)[0]

        def key():
            return json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]

        clock = time.monotonic()
        move_in_browser(desktop, key)
        report["move_seconds"] = round(time.monotonic() - clock, 2)
        destination, stored = destination_ledger(base, key())
        arrived, lost, not_offered, notes = reconcile(vimeo, source, destination, stored)
        report.update(arrived=len(arrived), lost=lost, not_offered_count=len(not_offered),
                      not_offered_by_vimeo=not_offered, notes=notes,
                      source_files_hashed=len(vimeo.hashes), different_source_files=len(set(vimeo.hashes.values())),
                      could_not_read=sorted(set(vimeo.unreadable)))
        if not source["videos"]:
            raise RuntimeError("The source account lists no videos, so the count proves nothing")
        if lost:
            raise RuntimeError(f"{len(lost)} item(s) that Vimeo offered did not arrive")
        if vimeo.unreadable:
            raise RuntimeError("Part of the source could not be read, so the count is not complete")
        if not args.real_vimeo and args.library == "full" and len(set(vimeo.hashes.values())) != len(vimeo.hashes):
            raise RuntimeError("Two files of the full rehearsal source have the same bytes, so a file stored under "
                               "the wrong video would not be caught")
        report["verdict"] = "PASS"
    except Exception as error:  # the judge must always write its report and clean up
        report["reason"] = f"{type(error).__name__}: {error}"
    finally:
        problems = []

        def attempt(step, action):  # one failed cleanup step must not skip the next one
            try:
                action()
            except Exception as error:
                problems.append(f"{step}: {type(error).__name__}: {error}")

        def stop_app():
            if process is not None:
                if desktop:
                    walk_judge.quit_app(desktop, process)
                walk_judge.kill_tree(process)

        def stop_rehearsal():
            if rehearsal is not None:
                rehearsal.shutdown()
                rehearsal.server_close()

        def uninstall():
            if installed and not args.keep:
                uninstaller = app / "unins000.exe"
                if uninstaller.is_file():
                    subprocess.run([str(uninstaller), *walk_judge.QUIET], timeout=600)
                deadline = time.monotonic() + 90
                while (app.exists() or walk_judge.registered_install()) and time.monotonic() < deadline:
                    time.sleep(0.5)
                report["uninstalled"] = not app.exists() and not walk_judge.registered_install()
                if not report["uninstalled"]:
                    problems.append("CuePorch is still installed after the move")

        def remove_temp():
            if not args.keep:
                shutil.rmtree(work, ignore_errors=True)
                if work.exists():
                    problems.append(f"The temporary folder {work} could not be removed")

        for step, action in (("Stop CuePorch", stop_app), ("Stop the rehearsal source", stop_rehearsal),
                             ("Uninstall", uninstall), ("Remove the temporary folder", remove_temp)):
            attempt(step, action)
        if problems:
            report["cleanup_problems"] = problems
            if report["verdict"] == "PASS":
                report.update(verdict="FAIL", reason="Nothing was lost, but the PC was not left clean.")
    return finish(0 if report["verdict"] == "PASS" else 1)


if __name__ == "__main__":
    sys.exit(main())
