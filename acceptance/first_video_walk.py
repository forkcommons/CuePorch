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
import urllib.error
import urllib.request
import winreg
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASES = "https://github.com/forkcommons/CuePorch/releases/download"
SIGNER = "CN=Scott Converse"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{0E4C2DB9-0C6C-45F3-8EC0-FE10E89A784E}_is1"
QUIET = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"]
LIMITS = [
    "Setup ran silent; a person clicks through the Setup pages.",
    "The app started headless with a temporary data folder; a person uses the Start menu.",
    "The clip is a 2-second synthetic video.",
    "Windows x64 only.",
    "The download carries no Mark of the Web, so the SmartScreen prompt a person sees is not in the time.",
    "The second half of the goal, lose nothing from a real Vimeo library, has no judge yet.",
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


def registered_install():
    """Return the folder of a CuePorch that Setup registered for this user or PC, in any folder."""
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, UNINSTALL_KEY) as key:
                try:
                    return winreg.QueryValueEx(key, "InstallLocation")[0] or "registered"
                except FileNotFoundError:
                    return "registered"
        except FileNotFoundError:
            continue
    return None


def kill_tree(process):
    """Stop a process this judge started, with its children, by process id."""
    if process.poll() is None:
        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass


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


def walk(desktop, clip, home):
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
            page.get_by_role("link", name="Manage library and embeds").first.click()
            page.wait_for_url("**/operator/library")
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
            video.evaluate("v => {v.muted = true; v.play().catch(() => {})}")
            page.wait_for_function("document.querySelector('#workDialog video').currentTime > 0.5", timeout=30000)
            played, width, source = video.evaluate("v => [v.currentTime, v.videoWidth, v.currentSrc]")
            stopped = time.monotonic()
            return dict(video_width=width, played_seconds=round(played, 2), stopped=stopped,
                        **viewing_copy(base, home, title, source))
        finally:
            browser.close()


def viewing_copy(base, home, title, source):
    """Prove that the video that played is the stored viewing copy, not the uploaded original."""
    key = json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]

    def read(path):
        request = urllib.request.Request(base + path, headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)

    works = [row for row in read("/api/library") if row["title"] == title]
    if len(works) != 1:
        raise RuntimeError(f"Expected one library work named {title!r}, found {len(works)}")
    work = read("/api/library/work/" + works[0]["id"])
    copies = [f["sha256"] for f in work["files"] if f["role"] == "playback"]
    if not copies:
        raise RuntimeError("The upload has no viewing copy; only the original could have played")
    if work["preview"] not in copies:
        raise RuntimeError("The preview that played is the original, not the stored viewing copy")
    with urllib.request.urlopen(source, timeout=30) as response:
        played = hashlib.sha256(response.read()).hexdigest()
    if played != work["preview"]:
        raise RuntimeError("The bytes that the video element loaded are not the stored viewing copy")
    return dict(viewing_copy_sha256=work["preview"])


def quit_app(desktop, process):
    base, _, token = desktop.partition("#")
    request = urllib.request.Request(base.split("/desktop", 1)[0] + "/desktop/api/quit", data=b"", method="POST",
                                     headers={"Authorization": "Bearer " + token})
    try:
        urllib.request.urlopen(request, timeout=10).close()
        process.wait(timeout=30)
    except (OSError, urllib.error.URLError, subprocess.TimeoutExpired):
        pass
    kill_tree(process)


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

    found = str(app) if app.exists() else registered_install()
    if found:
        report.update(verdict="NOT CLEAN", reason=f"CuePorch is already here ({found}). Use a PC without CuePorch.")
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
        installer = subprocess.Popen([str(setup), *QUIET])
        try:
            if installer.wait(timeout=600) != 0:
                raise RuntimeError(f"Setup exited with code {installer.returncode}")
        except subprocess.TimeoutExpired:
            kill_tree(installer)
            raise RuntimeError("Setup did not finish in 600 seconds")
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
        result = walk(desktop, clip, home)
        total = round(result.pop("stopped") - clock, 2)
        report.update(result)
        report["setup_to_playing_seconds"] = total
        if report["video_width"] <= 0:
            raise RuntimeError("The video element reported no picture")
        if total > args.limit_seconds:
            raise RuntimeError(f"First video took {total}s; the goal is {args.limit_seconds}s")
        report["verdict"] = "PASS"
    except Exception as error:  # the judge must always write its report and clean up
        report["reason"] = f"{type(error).__name__}: {error}"
    finally:
        problems = []
        try:
            if process is not None:
                if desktop:
                    quit_app(desktop, process)
                kill_tree(process)
            uninstaller = app / "unins000.exe"
            if installed and not args.keep:
                if uninstaller.is_file():
                    subprocess.run([str(uninstaller), *QUIET], timeout=600)
                # The Inno uninstaller hands off to a temporary copy and returns early.
                deadline = time.monotonic() + 90
                while (app.exists() or registered_install()) and time.monotonic() < deadline:
                    time.sleep(0.5)
                report["uninstalled"] = not app.exists() and not registered_install()
                if app.exists():
                    report["left_behind"] = sorted(str(path.relative_to(app)) for path in app.rglob("*"))[:20]
                if not report["uninstalled"]:
                    problems.append("CuePorch is still installed after the walk")
            if not args.keep:
                shutil.rmtree(work, ignore_errors=True)
                if work.exists():
                    problems.append(f"The temporary folder {work} could not be removed")
        except Exception as error:  # cleanup must not hide the report
            problems.append(f"Cleanup stopped: {type(error).__name__}: {error}")
        if problems:
            report["cleanup_problems"] = problems
            if report["verdict"] == "PASS":
                report.update(verdict="FAIL", reason="The goal time passed, but the PC was not left clean.")
    return finish(0 if report["verdict"] == "PASS" else 1)


if __name__ == "__main__":
    sys.exit(main())
