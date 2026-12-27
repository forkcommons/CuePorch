"""Judge the GOAL.md promise "lose nothing": move a Vimeo library and count what arrived.

The judge keeps two ledgers. It reads the source ledger from the Vimeo API itself, with
no CuePorch code, and hashes every file the API offers. It reads the destination ledger
from the installed public CuePorch release after the move. Then it sorts every source
item into one of three piles:

  arrived      the same bytes (or the same record) are in CuePorch
  lost         Vimeo offered it and CuePorch does not hold it
  not offered  the Vimeo API did not give it out, so the owner must export it by hand

Exit codes: 0 PASS (nothing lost), 1 FAIL, 2 NOT CLEAN (CuePorch is already installed).
"""

import argparse
import hashlib
import json
import os
import platform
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
    "privacy and embed settings",
    "thumbnails and chapter pictures",
    "folders, channels and groups",
    "viewer comments and review links",
    "previous versions and alternate audio",
    "live events, Event Series, forms, analytics and team roster",
    "the cue text inside a caption file that CuePorch converted",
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
        if token:
            self.headers["Authorization"] = "Bearer " + token

    def get(self, path):
        url = path if path.startswith("http") else self.base + path
        with urllib.request.urlopen(urllib.request.Request(url, headers=self.headers), timeout=60) as response:
            return json.load(response)

    def pages(self, path):
        """Yield every row of a paged listing; a listing the account cannot read yields nothing."""
        joiner = "&" if "?" in path else "?"
        following = path + joiner + "per_page=100"
        while following:
            try:
                body = self.get(following)
            except urllib.error.HTTPError as error:
                if error.code in (403, 404):
                    return
                raise
            yield from body.get("data", [])
            following = (body.get("paging") or {}).get("next")

    def digest(self, link):
        """Hash a file straight from the source. The media link needs no API headers."""
        sha, size = hashlib.sha256(), 0
        request = urllib.request.Request(link, headers={"User-Agent": self.headers["User-Agent"]})
        with urllib.request.urlopen(request, timeout=120) as response:
            for block in iter(lambda: response.read(1 << 20), b""):
                sha.update(block)
                size += len(block)
        return sha.hexdigest(), size


def source_ledger(vimeo):
    account = vimeo.get("/me")["uri"]
    videos = []
    for video in vimeo.pages("/me/videos"):
        number = video["uri"].rsplit("/", 1)[1]
        downloads = [d for d in video.get("download") or [] if d.get("link")]
        videos.append(dict(
            id=number, title=video.get("name"), duration=video.get("duration"),
            originals=[d for d in downloads if d.get("quality") == "source"],
            renditions=[d for d in downloads if d.get("quality") != "source"],
            captions=[t for t in vimeo.pages(video["uri"] + "/texttracks") if t.get("link")],
        ))
    showcases = []
    for album in vimeo.pages(account + "/albums"):
        members = [m["uri"].rsplit("/", 1)[1] for m in vimeo.pages(album["uri"] + "/videos")]
        showcases.append(dict(id=album["uri"].rsplit("/", 1)[1], title=album.get("name"), members=members))
    return dict(account=account, videos=videos, showcases=showcases)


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
    def read(path):
        request = urllib.request.Request(base + path, headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)

    works = {}
    for row in read("/api/library"):
        if row.get("vimeo_source") and row.get("source"):
            detail = read("/api/library/work/" + row["id"])
            works[row["source"].rstrip("/").rsplit("/", 1)[1]] = dict(
                work=row["id"], title=detail.get("source_title"), duration=row.get("duration_seconds"),
                says=detail.get("disposition"), files=detail.get("files", []))
    showcases = {str(s.get("source_id")): s for s in read("/api/migration").get("showcases", [])}
    return dict(works=works, showcases=showcases)


def reconcile(vimeo, source, destination):
    """Sort every source item into arrived, lost or not offered. Returns the three piles and notes."""
    arrived, lost, not_offered, notes = [], [], [], []

    def held(work, role):
        return {f["sha256"]: f for f in work["files"] if f.get("role") == role}

    for video in source["videos"]:
        label = f"video {video['id']} ({video['title']})"
        work = destination["works"].get(video["id"])
        if not work:
            lost.append(label + ": no library record")
            continue
        arrived.append(label + ": record")
        if work["title"] != video["title"]:
            lost.append(f"{label}: title is now {work['title']!r}")
        if video["duration"] is not None and work["duration"] is not None and abs(video["duration"] - work["duration"]) > 1:
            lost.append(f"{label}: duration {video['duration']}s is now {work['duration']}s")
        if video["originals"]:
            digest, _ = vimeo.digest(video["originals"][0]["link"])
            (arrived if digest in held(work, "original") else lost).append(label + ": original file, byte for byte")
        elif video["renditions"]:
            not_offered.append(f"{label}: original file (Vimeo offers viewing copies only; CuePorch says {work['says']!r})")
            copies = held(work, "playback")
            sizes = {f.get("bytes") for f in copies.values()}
            matched = None
            for rendition in sorted(video["renditions"], key=lambda d: d.get("size") or 0, reverse=True):
                if rendition.get("size") in sizes or not rendition.get("size"):
                    if vimeo.digest(rendition["link"])[0] in copies:
                        matched = rendition
                        break
            (arrived if matched else lost).append(label + ": viewing copy, byte for byte")
            largest = max(video["renditions"], key=lambda d: d.get("size") or 0)
            if matched and matched is not largest:
                notes.append(f"{label}: CuePorch kept a smaller viewing copy than the largest one Vimeo offers")
        else:
            not_offered.append(f"{label}: any media file (CuePorch says {work['says']!r})")
        captions = held(work, "caption")
        languages = {f.get("language") for f in captions.values()}
        for track in video["captions"]:
            name = f"{label}: caption {track.get('language') or track.get('name') or '?'}"
            if vimeo.digest(track["link"])[0] in captions:
                arrived.append(name + ", byte for byte")
            elif track.get("language") in languages:
                arrived.append(name + ", converted")
                notes.append(name + " was converted; the cue text was not compared")
            else:
                lost.append(name)

    for showcase in source["showcases"]:
        label = f"showcase {showcase['id']} ({showcase['title']})"
        held_showcase = destination["showcases"].get(showcase["id"])
        if not held_showcase:
            lost.append(label + ": no showcase record")
            continue
        arrived.append(label + ": record")
        members = set(held_showcase.get("members", []))
        for member in showcase["members"]:
            work = destination["works"].get(member)
            if not work:
                not_offered.append(f"{label}: member video {member} is not in this account's video list")
            elif work["work"] in members:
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
    p.add_argument("--report", type=Path, default=Path("lose-nothing.json"))
    p.add_argument("--keep", action="store_true", help="Do not uninstall afterwards.")
    args = p.parse_args()
    if platform.system() != "Windows" or platform.machine().lower() not in ("amd64", "x86_64"):
        p.error("This judge supports Windows x64 only.")
    token = os.environ.get(args.token_env) if args.real_vimeo else None
    if args.real_vimeo and not token:
        p.error(f"--real-vimeo needs the token in the environment variable {args.token_env}.")
    version = args.version or subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "packaging/release_identity.py")],
        capture_output=True, text=True, check=True).stdout.strip()
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs/ForkCommons/CuePorch"
    report = dict(version=version, source="real Vimeo account" if args.real_vimeo else "account-free rehearsal source",
                  limits=LIMITS, verdict="FAIL")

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
            rehearsal = build_server(work / "fixture")
            threading.Thread(target=rehearsal.serve_forever, daemon=True).start()
            api = f"http://127.0.0.1:{rehearsal.server_port}"
            environment["CUEPORCH_SIMULATOR"] = api
        vimeo = Vimeo(api, token or "cueporch-fixture")  # the rehearsal source has one fixed login
        source = source_ledger(vimeo)
        report["source_counts"] = dict(
            videos=len(source["videos"]), showcases=len(source["showcases"]),
            captions=sum(len(v["captions"]) for v in source["videos"]),
            videos_with_original=sum(bool(v["originals"]) for v in source["videos"]),
            videos_with_viewing_copy_only=sum(bool(not v["originals"] and v["renditions"]) for v in source["videos"]),
            videos_with_no_file=sum(not v["originals"] and not v["renditions"] for v in source["videos"]))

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
        arrived, lost, not_offered, notes = reconcile(vimeo, source, destination_ledger(base, key()))
        report.update(arrived=len(arrived), lost=lost, not_offered_by_vimeo=not_offered, notes=notes)
        if not arrived:
            raise RuntimeError("Nothing arrived, so the count proves nothing")
        if lost:
            raise RuntimeError(f"{len(lost)} item(s) that Vimeo offered did not arrive")
        report["verdict"] = "PASS"
    except Exception as error:  # the judge must always write its report and clean up
        report["reason"] = f"{type(error).__name__}: {error}"
    finally:
        problems = []
        try:
            if process is not None:
                if desktop:
                    walk_judge.quit_app(desktop, process)
                walk_judge.kill_tree(process)
            if rehearsal is not None:
                rehearsal.shutdown()
                rehearsal.server_close()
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
            if not args.keep:
                shutil.rmtree(work, ignore_errors=True)
                if work.exists():
                    problems.append(f"The temporary folder {work} could not be removed")
        except Exception as error:  # cleanup must not hide the report
            problems.append(f"Cleanup stopped: {type(error).__name__}: {error}")
        if problems:
            report["cleanup_problems"] = problems
            if report["verdict"] == "PASS":
                report.update(verdict="FAIL", reason="Nothing was lost, but the PC was not left clean.")
    return finish(0 if report["verdict"] == "PASS" else 1)


if __name__ == "__main__":
    sys.exit(main())
