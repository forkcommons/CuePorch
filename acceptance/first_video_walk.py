"""Judge the GOAL.md number: public download to first playing video on a clean Windows PC.

Exit codes: 0 PASS, 1 FAIL, 2 NOT CLEAN (CuePorch is already installed; nothing was changed).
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
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASES = "https://github.com/forkcommons/CuePorch/releases/download"
SIGNER = "CN=Scott Converse"
QUIET = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
LIMITS = [
    "Setup ran silent; a person clicks through the Setup pages.",
    "The app started headless with a temporary data folder; a person uses the Start menu.",
    "The clip is a 2-second synthetic video.",
    "Windows x64 only.",
]


def fetch(url, target):
    request = urllib.request.Request(url, headers={"User-Agent": "cueporch-first-video-walk"})
    with urllib.request.urlopen(request, timeout=60) as response, target.open("wb") as out:
        shutil.copyfileobj(response, out, 1 << 20)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def published_hash(sums, name):
    for line in sums.read_text(encoding="utf8").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == name:
            return parts[0].lower()
    raise RuntimeError(f"{name} is not listed in the published SHA256SUMS.txt")


def signature(path):
    script = (
        "$s = Get-AuthenticodeSignature -LiteralPath $env:WALK_SETUP;"
        "[pscustomobject]@{status = [string]$s.Status; subject = $s.SignerCertificate.Subject;"
        "timestamped = [bool]$s.TimeStamperCertificate} | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=dict(os.environ, WALK_SETUP=str(path)), capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def make_clip(path):
    import imageio_ffmpeg

    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=256x144:r=24:d=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path)],
        check=True,
    )


def wait_for_desktop(process, home):
    marker = home / "desktop-session.json"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"CuePorch exited with code {process.returncode} before it was ready")
        try:
            return json.loads(marker.read_text(encoding="utf8"))["url"]
        except (FileNotFoundError, PermissionError, json.JSONDecodeError, KeyError):
            time.sleep(0.2)
    raise TimeoutError("CuePorch gave no desktop session in 120 seconds")


def walk(desktop, clip):
    """Follow the Desktop Quickstart in a browser: setup, operator console, upload, play."""
    from playwright.sync_api import expect, sync_playwright

    base = desktop.split("/desktop", 1)[0]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel=os.getenv("CUEPORCH_BROWSER_CHANNEL", "msedge"))
        try:
            page = browser.new_page()
            page.goto(desktop)
            page.get_by_label("Institution name").fill("First video walk")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_contain_text("Setup saved.", timeout=60000)
            page.get_by_role("link", name="Open operator console").click()
            page.wait_for_url("**/operator")
            page.goto(base + "/operator/library")
            page.wait_for_function("typeof document.querySelector('#load')?.onclick === 'function'")
            page.get_by_role("button", name="Load library").click()
            expect(page.locator("#result")).to_have_text("Library loaded.", timeout=30000)
            page.get_by_role("button", name="Upload", exact=True).click()
            dialog = page.get_by_role("dialog", name="Upload files")
            dialog.get_by_label("Choose files").set_input_files(str(clip))
            dialog.get_by_role("button", name="Upload selected files").click()
            expect(dialog.get_by_role("status")).to_have_text("All files added.", timeout=120000)
            dialog.get_by_role("button", name="Close").click()
            title = clip.stem
            menu = page.locator("details.work-menu").filter(has=page.get_by_label("Actions for " + title, exact=True))
            menu.locator("summary").click()
            menu.get_by_role("button", name="Video info", exact=True).click()
            details = page.locator("#workDialog")
            details.get_by_role("button", name="Load video preview").click()
            video = details.locator("video")
            width = video.evaluate("async v => {v.muted = true; await v.play(); return v.videoWidth}")
            page.wait_for_function("document.querySelector('#workDialog video').currentTime > 0.5", timeout=30000)
            played = video.evaluate("v => v.currentTime")
            return dict(video_width=width, played_seconds=round(played, 2))
        finally:
            browser.close()


def quit_app(desktop, process):
    import requests

    base, _, token = desktop.partition("#")
    try:
        requests.post(base.split("/desktop", 1)[0] + "/desktop/api/quit", timeout=10,
                      headers={"Authorization": "Bearer " + token})
    except requests.RequestException:
        pass
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        process.terminate()
        process.wait(timeout=15)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", help="Release to judge. Default: this checkout's release identity.")
    p.add_argument("--limit-seconds", type=float, default=300, help="GOAL.md number: Setup start to playing video.")
    p.add_argument("--expect-sha256", help="Reviewed Setup hash. The walk stops if the download differs.")
    p.add_argument("--report", type=Path, default=Path("first-video-walk.json"))
    p.add_argument("--keep", action="store_true", help="Do not uninstall afterwards.")
    args = p.parse_args()
    if platform.system() != "Windows" or platform.machine().lower() not in ("amd64", "x86_64"):
        p.error("This judge supports Windows x64 only.")
    version = args.version or subprocess.run(
        [sys.executable, str(ROOT / "packaging/release_identity.py")], capture_output=True, text=True, check=True,
    ).stdout.strip()
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs/ForkCommons/CuePorch"
    launcher = app / "CuePorch.exe"
    report = dict(version=version, limit_seconds=args.limit_seconds, limits=LIMITS,
                  windows=platform.platform(), verdict="FAIL")

    def finish(code):
        args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
        print(json.dumps(report, indent=2))
        print(report["verdict"])
        return code

    if app.exists():
        report.update(verdict="NOT CLEAN", reason=f"{app} exists. Use a PC without CuePorch.")
        return finish(2)

    work = Path(tempfile.mkdtemp(prefix="cueporch-walk-"))
    home = work / "library"
    name = f"CuePorch-{version}-Windows-x64-Setup.exe"
    setup, sums, clip = work / name, work / "SHA256SUMS.txt", work / "First walk clip.mp4"
    process = desktop = None
    installed = False
    try:
        started = time.monotonic()
        fetch(f"{RELEASES}/v{version}/SHA256SUMS.txt", sums)
        fetch(f"{RELEASES}/v{version}/{name}", setup)
        report["download_seconds"] = round(time.monotonic() - started, 2)
        actual, published = sha256(setup), published_hash(sums, name)
        report.update(setup_bytes=setup.stat().st_size, setup_sha256=actual)
        if actual != published:
            raise RuntimeError("The download does not match the published SHA256SUMS.txt")
        if args.expect_sha256 and actual != args.expect_sha256.lower():
            raise RuntimeError("The download does not match the reviewed --expect-sha256 value")
        signed = signature(setup)
        report["signature"] = signed
        if signed["status"] != "Valid" or signed["subject"].split(",", 1)[0] != SIGNER or not signed["timestamped"]:
            raise RuntimeError("Setup has no valid timestamped signature from " + SIGNER)
        make_clip(clip)

        clock = time.monotonic()
        installed = True
        subprocess.run([str(setup), *QUIET], check=True, timeout=600)
        report["install_seconds"] = round(time.monotonic() - clock, 2)
        if not launcher.is_file():
            raise RuntimeError(f"Setup finished but {launcher} is missing")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        process = subprocess.Popen([str(launcher), "--data", str(home), "--headless"],
                                   env=dict(os.environ, CUEPORCH_DESKTOP_PORT=str(port)))
        desktop = wait_for_desktop(process, home)
        report["ready_seconds"] = round(time.monotonic() - clock, 2)
        report.update(walk(desktop, clip))
        total = round(time.monotonic() - clock, 2)
        report["setup_to_playing_seconds"] = total
        if report["video_width"] <= 0:
            raise RuntimeError("The video element reported no picture")
        if total > args.limit_seconds:
            raise RuntimeError(f"First video took {total}s; the goal is {args.limit_seconds}s")
        report["verdict"] = "PASS"
    except Exception as error:  # the judge must always write its report and clean up
        report["reason"] = f"{type(error).__name__}: {error}"
    finally:
        if process is not None:
            if desktop:
                quit_app(desktop, process)
            elif process.poll() is None:
                process.terminate()
        uninstaller = app / "unins000.exe"
        if installed and not args.keep and uninstaller.is_file():
            subprocess.run([str(uninstaller), *QUIET], timeout=600)
            # The Inno uninstaller hands off to a temporary copy and returns early.
            deadline = time.monotonic() + 90
            while app.exists() and time.monotonic() < deadline:
                time.sleep(0.5)
            report["uninstalled"] = not app.exists()
            if app.exists():
                report["left_behind"] = sorted(str(path.relative_to(app)) for path in app.rglob("*"))[:20]
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
    return finish(0 if report["verdict"] == "PASS" else 1)


if __name__ == "__main__":
    sys.exit(main())
