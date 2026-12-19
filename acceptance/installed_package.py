"""Exercise the installed launcher or run a fresh headless source rehearsal."""

import argparse, csv, hashlib, io, json, os, platform, shutil, socket, subprocess, sys, tempfile, threading, time
from contextlib import ExitStack
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4
import requests
from playwright.sync_api import expect, sync_playwright
from demo_source import build_server
from browser import chromium
from installed_accessibility import check_first_use_accessibility
from installed_library import check_bulk_library, check_folders
from installed_trash import check_private
from installed_cards import check_cards
from installed_versions import check_versions, generate_replacement
from installed_review_links import check_review_defaults, check_review_links
from installed_seller_exports import check_seller_exports
from installed_upload import check_uploads
from installed_privacy import check_folder_privacy, check_privacy, check_privacy_defaults
from installed_migrated_privacy import TRANSFER_PASSWORD, check_migrated_privacy
from installed_video_details import check_imported_video_details, check_video_details, check_workspace
from installed_panorama import check_panorama
from installed_embed_builder import check_embed_builder
from installed_file_links import check_file_links
from installed_appearance import check_appearance
from installed_languages import check_languages
from installed_viewer_locales import check_viewer_locales
from installed_audio_tracks import check_audio_tracks
from installed_caption_generation import check_caption_generation, speech_video
from installed_interactivity import check_chapters
from installed_presentation import check_presentation
from installed_ratings import check_ratings
from installed_registration import check_registration
from installed_analytics import check_analytics
from installed_advanced_analytics import check_advanced_analytics
from installed_community_analytics import check_community_analytics
from installed_discovery import check_discovery, check_empty_operator_home
from installed_audience_accounts import check_audience_accounts
from installed_audience_collections import check_audience_collections
from installed_audience_comments import check_audience_comments
from installed_governance_matrix import check_governance_matrix
from installed_team_accounts import PASSWORD as TEAM_PASSWORD, TEAM, check_team_accounts
from installed_workspaces import check_workspaces
from installed_regions import PROXY_ADDRESS
from installed_editing import check_editing, fixture as editor_fixture
from installed_approval_controls import check_approval_controls
from installed_events import check_event_calendar, check_event_chat, check_event_embed_policy, check_event_engagement, check_event_setup
from installed_events import check_event_regions, check_restricted_events
from installed_recording import check_recording, check_voice_prompter
from installed_showcases import check_showcases, check_transferred_showcase
from installed_timeline import check_timeline, timeline_fixtures
from installed_brand_kits import check_brand_kits, check_studio_brand_kits
from installed_parity_journey import check_four_role_journey, check_section2_navigation_activity
from installed_workspace_tour import check_workspace_tour

p = argparse.ArgumentParser()
p.add_argument("launcher", type=Path)
p.add_argument("baseline", type=Path)
p.add_argument("report", type=Path)
p.add_argument("--source", action="store_true", help="Run desktop_service.py as the launcher for a fresh rehearsal")
p.add_argument("--review-push", action="store_true", help="Use the local encrypted review push receiver")
p.add_argument("--caption-speech", type=Path, help="Synthetic narration for the installed local TextFlowKit runtime")
p.add_argument(
    "--windows-setup",
    type=Path,
    help="Install into the isolated launcher directory and verify the generated Start menu shortcut",
)
p.add_argument(
    "--windows-baseline-setup",
    type=Path,
    help="Exercise an upgrade from the released 0.2.0 Setup executable",
)
p.add_argument("--only", choices=("fresh", "0.1.0", "0.2.0"),
               help="Run just one available installation case")
focused = p.add_mutually_exclusive_group()
focused.add_argument("--analytics-only", action="store_true", help="Test migration and the analytics reports on the installed package")
focused.add_argument("--discovery-only", action="store_true", help="Test migration and public discovery on the installed package")
focused.add_argument("--audience-accounts-only", action="store_true", help="Test migration, discovery and viewer accounts on the installed package")
focused.add_argument("--audio-tracks-only", action="store_true", help="Test migration and alternate audio on the installed package")
focused.add_argument("--team-only", action="store_true", help="Test migration and team access on the installed package")
focused.add_argument("--cutover-only", action="store_true", help="Test Vimeo migration, team access and embed replacement")
focused.add_argument("--creator-only", action="store_true", help="Test recording, timeline editing and render recovery")
focused.add_argument("--editor-design-only", action="store_true", help="Render template, text and canvas projects")
focused.add_argument("--catalog-scale-only", action="store_true", help="Reopen and search a 25,002-record catalog")
focused.add_argument("--library-batch-only", action="store_true", help="Test bulk Library operations and individual playback")
focused.add_argument("--panorama-only", action="store_true", help="Test migration and browser panoramic video playback")
focused.add_argument("--brand-kits-only", action="store_true", help="Test branding in the player and the timeline")
focused.add_argument("--event-setup-only", action="store_true", help="Test event presets, reuse, calendar and audience settings")
focused.add_argument("--caption-generation-only", action="store_true",
                     help="Test real local TextFlowKit captions and their approval gate after fresh setup")
focused.add_argument("--parity-journeys-only", action="store_true",
                     help="Test the installed four-role parity journey and section 2 navigation/help/activity")
focused.add_argument("--webinar-mail-only", action="store_true",
                     help="Check localized webinar mail and sign-in fallback through a local TLS relay")
focused.add_argument("--organization-analytics-only", action="store_true",
                     help="Check aggregate reporting from an enrolled HTTPS workspace")
focused.add_argument("--organization-flows-only", action="store_true",
                     help="Check organization claim, sign-in, account link and grant withdrawal")
focused.add_argument("--portable-presets-only", action="store_true",
                     help="Move appearance, registration and defaults between installed workspaces")
focused.add_argument("--unified-presets-only", action="store_true",
                     help="Exercise the six-kind unified preset lifecycle and management UI")
focused.add_argument("--visual-highlights-only", action="store_true",
                     help="Generate and render a private reel through a controlled visual model")
focused.add_argument("--ai-usage-only", action="store_true",
                     help="Verify the AI usage ledger, exports, soft caps and UI summaries")
p.add_argument("--analytics-region-proxy", action="store_true",
               help="Exercise the trusted region source and tracking opt-outs using a second loopback IP")
p.add_argument("--analytics-bandwidth", action="store_true", help="Measure real ranged and full media responses")
p.add_argument("--analytics-unique", action="store_true", help="Check distinct viewers and browser identity coverage")
p.add_argument("--analytics-captions", action="store_true", help="Check usage of captions actually shown during playback")
p.add_argument("--analytics-community", action="store_true", help="Check audience likes and published comment reporting")
p.add_argument("--tested-package", type=Path, help="Native package installed for this rehearsal")
args = p.parse_args()
if args.source and (args.only != "fresh" or args.windows_setup or args.windows_baseline_setup):
    p.error("--source requires --only fresh and runs without an installer")
if args.windows_baseline_setup and not args.windows_setup:
    p.error("--windows-baseline-setup requires --windows-setup")
if args.only == "0.2.0" and not args.windows_baseline_setup:
    p.error("--only 0.2.0 requires --windows-baseline-setup")
if args.caption_generation_only and (args.only != "fresh" or not args.caption_speech):
    p.error("--caption-generation-only requires --only fresh and --caption-speech")
if args.parity_journeys_only and args.only != "fresh":
    p.error("--parity-journeys-only requires --only fresh")
if args.webinar_mail_only and args.only != "fresh":
    p.error("--webinar-mail-only requires --only fresh")
if args.organization_analytics_only and args.only != "fresh":
    p.error("--organization-analytics-only requires --only fresh")
if args.organization_flows_only and args.only != "fresh":
    p.error("--organization-flows-only requires --only fresh")
if args.portable_presets_only and args.only != "fresh":
    p.error("--portable-presets-only requires --only fresh")
if args.unified_presets_only and args.only != "fresh":
    p.error("--unified-presets-only requires --only fresh")
if args.visual_highlights_only and args.only != "fresh":
    p.error("--visual-highlights-only requires --only fresh")
if args.ai_usage_only and args.only != "fresh":
    p.error("--ai-usage-only requires --only fresh")
results = []
first_use_accessibility = None

def streamed_sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def save_report():
    proof = dict(
        execution="source" if args.source else "installed",
        platform=platform.system(),
        machine=platform.machine(),
        launcher_sha256=streamed_sha256(args.launcher),
    )
    if first_use_accessibility is not None:
        proof["first_use_accessibility"] = first_use_accessibility

    if args.source:
        repo = args.launcher.resolve().parent
        source_commit = None
        source_dirty = None
        try:
            source_commit = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            ).stdout.strip()
            _diff_proc = subprocess.run(
                ["git", "-C", str(repo), "diff", "--quiet", "HEAD", "--"],
                capture_output=True,
                timeout=10,
            )
            if _diff_proc.returncode not in (0, 1):
                raise subprocess.CalledProcessError(
                    _diff_proc.returncode,
                    _diff_proc.args,
                    _diff_proc.stdout,
                    _diff_proc.stderr,
                )
            _untracked_proc = subprocess.run(
                ["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard", "-z"],
                capture_output=True,
                timeout=10,
            )
            if _untracked_proc.returncode != 0:
                raise subprocess.CalledProcessError(
                    _untracked_proc.returncode,
                    _untracked_proc.args,
                    _untracked_proc.stdout,
                    _untracked_proc.stderr,
                )
            source_dirty = (_diff_proc.returncode == 1) or bool(_untracked_proc.stdout)
        except (OSError, subprocess.SubprocessError):
            source_dirty = None

        proof["source_commit"] = source_commit
        proof["source_dirty"] = source_dirty

        ui_package = repo / "ui" / "package.json"
        if ui_package.exists():
            proof["product_version"] = json.loads(ui_package.read_text(encoding="utf8"))["version"]
    else:
        package = args.windows_setup or args.tested_package
        if package:
            proof["installer_sha256"] = streamed_sha256(package)
            proof["installer_name"] = package.name
            receipt_path = package.with_name('package-receipt.json')
            if receipt_path.is_file():
                receipt = json.loads(receipt_path.read_text(encoding='utf8'))
                if (receipt['artifact'], receipt['sha256']) != (package.name, proof['installer_sha256']):
                    raise ValueError('The build receipt does not identify the tested package.')
                proof.update(source_commit=receipt['commit'], source_tree=receipt['git_tree'],
                             source_dirty=receipt['source_dirty'], product_version=receipt['version'])
        if harness_commit := os.environ.get("GITHUB_SHA"):
            proof["harness_commit"] = harness_commit

    args.report.write_text(
        json.dumps([dict(row, **proof) for row in results], indent=2),
        encoding="utf8",
    )


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def shut_down(proc, base, desktop, home):
    response = requests.post(base + "/desktop/api/quit", timeout=10,
                             headers={"Authorization": "Bearer " + desktop.split("#")[1]})
    response.raise_for_status()
    assert proc.wait(timeout=20) == 0, f"{home.name}: CuePorch reported a shutdown error"


def install_windows(setup, home):
    subprocess.run(
        [
            str(setup.resolve()),
            "/VERYSILENT",
            "/SUPPRESSMSGBOXES",
            "/NORESTART",
            "/DIR=" + str(args.launcher.resolve().parent),
            "/LIBRARY=" + str(home),
        ],
        check=True,
    )
    shortcut_script = """
    $link=Join-Path ([Environment]::GetFolderPath('Programs')) 'ForkCommons/CuePorch.lnk'
    $shortcut=(New-Object -ComObject WScript.Shell).CreateShortcut($link)
    [pscustomobject]@{target=$shortcut.TargetPath; arguments=$shortcut.Arguments}|ConvertTo-Json -Compress
    """
    link = json.loads(
        subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", shortcut_script],
            text=True,
        )
    )
    assert Path(link["target"]).resolve() == args.launcher.resolve(), link[
        "target"
    ]
    assert link["arguments"] == '--data "' + str(home) + '"', link[
        "arguments"
    ]

def wait_for_desktop(proc, home):
    marker = home / "desktop-session.json"
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{home.name}: CuePorch service exited with code {proc.returncode}")
        try:
            return json.loads(marker.read_text(encoding="utf8"))["url"]
        except (FileNotFoundError, PermissionError, json.JSONDecodeError):
            time.sleep(0.1)
    service_log = home / "service.log"
    log_size = service_log.stat().st_size if service_log.is_file() else None
    raise TimeoutError(f"{home.name}: no readable desktop session after 60 seconds. Service log bytes: {log_size}")


def start_candidate(home, env):
    launcher = str(args.launcher.resolve())
    if args.source:
        home.mkdir(parents=True, exist_ok=True)
        with (home / "service.log").open("ab") as log:
            return subprocess.Popen([sys.executable, launcher, "--data", str(home)],
                                    stdout=log, stderr=log, env=env)
    return subprocess.Popen([launcher, "--data", str(home), "--headless"], env=env)


def stop_candidate(proc):
    if proc.poll() is None:
        import psutil

        for child in psutil.Process(proc.pid).children(recursive=True):
            child.terminate()
        proc.terminate()
        proc.wait()


def prepare_recovery(base, auth, email):
    def owner(method, path, body=None):
        response = requests.request(method, base + path, headers=TEAM | auth, json=body, timeout=10)
        response.raise_for_status()
        return response.json()

    roster = owner("GET", "/api/team/members")
    member = next(row["id"] for row in roster["members"] if row["email"] == email)
    folders = owner("GET", "/api/library/folders")
    parent = next(folder["id"] for folder in folders if folder["name"] == "Station programs")
    group = owner("POST", "/api/team/groups", dict(name="Archive editors", members=[member], folders=[parent],
                                                   edit_folders=[parent]))
    inventory = owner("GET", "/api/library")
    works = {work["title"]: work["id"] for work in inventory if work["quality"] != "owner file needed"}
    public = owner("PUT", f"/api/library/work/{works['Station meeting']}/source-privacy", {})
    restricted = owner("GET", f"/api/library/work/{works['Migrated password']}")
    return group["id"], public["paths"]["watch"], restricted["embed"]


def rehearse_workspace_switch(page, browser, base, home, env, auth, email, private_work, group, source, museum, venue):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    second = f"http://127.0.0.1:{port}"
    directory = home.with_name(home.name + "-arts")
    proc = start_candidate(directory, env | {"CUEPORCH_DESKTOP_PORT": str(port)})
    try:
        from installed_workspace_cutover import check_workspace_cutover

        desktop = wait_for_desktop(proc, directory)
        shell = {"Authorization": "Bearer " + desktop.split("#", 1)[1]}
        requests.post(second + "/desktop/api/setup", headers=shell, timeout=15,
                      json={"institution": "Independent arts workspace"}).raise_for_status()
        keys = json.loads((directory / "operator.json").read_text(encoding="utf8"))
        other_auth = {"Authorization": "Bearer " + keys["operator"]}
        receipt = check_workspaces(page, browser, base, auth, second, other_auth, email, private_work, group)
        receipt["migration_cutover"] = check_workspace_cutover(
            browser, (base, auth), (second, other_auth), directory, source, museum, venue,
        )
        shut_down(proc, second, desktop, directory)
        return receipt
    finally:
        stop_candidate(proc)


def rehearse_portable_presets(browser, base, home, env, source_key):
    from installed_portable_presets import check_portable_presets

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    second = f"http://127.0.0.1:{port}"
    directory = home.with_name(home.name + "-preset-destination")
    proc = start_candidate(directory, env | {"CUEPORCH_DESKTOP_PORT": str(port)})
    try:
        desktop = wait_for_desktop(proc, directory)
        shell = {"Authorization": "Bearer " + desktop.split("#", 1)[1]}
        requests.post(second + "/desktop/api/setup", headers=shell, timeout=15,
                      json={"institution": "Portable preset destination"}).raise_for_status()
        keys = json.loads((directory / "operator.json").read_text(encoding="utf8"))
        result = check_portable_presets(browser, base, source_key, second, keys["operator"])
        shut_down(proc, second, desktop, directory)
        return result
    finally:
        stop_candidate(proc)


def rehearse_account_restore(browser, base, home, env, auth, email, private_work, recovery, museum, venue):
    group, public_link, restricted_embed, work_ids, rendition_link = recovery
    snapshot = home.with_name(home.name + "-recovered")
    portable = home.with_name(home.name + "-portable")
    export = Path(__file__).resolve().parents[1] / "export_institution.py"
    subprocess.run([sys.executable, str(export), str(home / "collection"), str(home / "institution.sqlite"),
                    str(portable)], check=True)
    rights = json.loads((portable / "rights-and-routes.json").read_text(encoding="utf8"))
    editor = next(member for member in rights["team_member"] if member["email"] == email)
    assert "password_hash" not in editor and not {"team_session", "team_invitation"} & rights.keys()
    assert any(edge["team_group"] == group and edge["member"] == editor["id"] for edge in rights["team_group_member"])
    assert any(edge["team_group"] == group and edge["permission"] == "edit" for edge in rights["team_group_folder"])
    assert any(row["work"] == private_work for row in rights["library_video_details"])
    assert any(row["work"] == public_link.rsplit("/", 1)[1] for row in rights["video_file_link"])
    brand, = rights["team_branding"]
    assert brand["label"] == "Station archive" and brand["artwork"]["mime"] == "image/jpeg"
    hashes = json.loads((portable / "SHA256.json").read_text(encoding="utf8"))
    for file, digest in hashes.items():
        with (portable / file).open("rb") as media:
            assert hashlib.file_digest(media, "sha256").hexdigest() == digest

    # Rehearse a pre-existing history independently of the local model runtime.
    past_batch = dict(id="71de7eef-7209-4d0c-a197-93ba6da89f6b", source="en", target="fr", folder=None,
                      created=1, items=[dict(work=private_work, title="Exhibition cut", state="waiting",
                                             job="caption-0b88ca56d18946d0bdf8fa438c74bcc8", reason=None)])
    rights["subtitle_translation_batches"] = [past_batch]
    rights_file = portable / "rights-and-routes.json"
    rights_file.write_text(json.dumps(rights), encoding="utf8")
    hashes[rights_file.name] = streamed_sha256(rights_file)
    (portable / "SHA256.json").write_text(json.dumps(hashes), encoding="utf8")

    shutil.copytree(home, snapshot, ignore=shutil.ignore_patterns("desktop-session.json", "desktop.lock", "service.log"))
    launcher = [str(args.launcher.resolve())]
    if args.source:
        launcher.insert(0, sys.executable)
    subprocess.run([*launcher, "--data", str(snapshot), "--restore-translation-history", str(portable)],
                   env=env, timeout=30, check=True)
    proc = start_candidate(snapshot, env)
    previous = museum.embed
    try:
        desktop = wait_for_desktop(proc, snapshot)
        response = requests.get(base + "/api/library", headers=auth, timeout=10)
        response.raise_for_status()
        assert {work["id"] for work in response.json()} == work_ids
        history = f"{base}/api/library/subtitle-translations/{past_batch['id']}"
        assert requests.get(history, timeout=10).status_code == 403
        restored_history = requests.get(history, headers=auth, timeout=10)
        restored_history.raise_for_status()
        assert restored_history.json() == past_batch | {"restored": True}
        assert requests.put(history, headers=auth, timeout=10).status_code == 409
        rendition = requests.get(base + rendition_link, headers={"Range": "bytes=0-63"}, timeout=10)
        assert rendition.status_code == 206 and len(rendition.content) == 64
        with browser.new_context() as guest:
            restored = guest.new_page()
            assert restored.goto(base + "/watch").ok
            expect(restored.locator(".workspace-mark")).to_have_text("Station archive")
            assert restored.locator(".workspace-mark img").evaluate("async img => {await img.decode(); return img.naturalWidth}") == 48
            assert restored.goto(base + public_link).ok
            assert restored.locator("video").evaluate("async v => {v.muted=true; await v.play(); return v.videoWidth}") == 320
            museum.embed = base + restricted_embed
            restored.goto(venue)
            frame = restored.frame_locator("iframe")
            expect(frame.get_by_label("Video password")).to_be_visible()
            frame.get_by_label("Video password").fill(TRANSFER_PASSWORD)
            frame.get_by_role("button", name="Watch video").click()
            width = frame.locator("video").evaluate("async v => {v.muted=true; await v.play(); return v.videoWidth}")
            assert width == 320
            media = f"{base}/team/video/{private_work}/media"
            assert guest.request.get(media).status == 401
            assert guest.request.post(base + "/api/team/session", headers=TEAM,
                                      data={"email": email, "password": TEAM_PASSWORD}).ok
            restored.goto(base + "/team")
            restored.get_by_role("link", name="Exhibition cut", exact=True).click()
            expect(restored.get_by_role("link", name="Edit video details")).to_be_visible()
            assert restored.locator("video").evaluate("async v => {v.muted=true; await v.play(); return v.videoWidth}") == 320
            assert requests.get(media, timeout=10).status_code == 401
        shut_down(proc, base, desktop, snapshot)
        return dict(offline_copy_recovered=True, portable_hash_files=len(hashes), retained_inventory=len(work_ids),
                    protected_embed_width=width, public_and_group_video_width=320,
                    source_rights_and_edit_group_retained=True, portable_team_secrets_excluded=True,
                    migrated_direct_link_recovered=True, workspace_branding_restored=True,
                    portable_translation_history_restored_without_requeue=True)
    finally:
        museum.embed = previous
        stop_candidate(proc)


def prepare_previous_windows(home, source, venue):
    install_windows(args.windows_baseline_setup, home)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [str(args.launcher.resolve()), "--data", str(home), "--headless"],
        env=dict(os.environ, CUEPORCH_DESKTOP_PORT=str(port), CUEPORCH_SIMULATOR=source),
    )
    try:
        desktop = wait_for_desktop(proc, home)
        with sync_playwright() as pw:
            browser = chromium(pw)
            page = browser.new_page()
            page.goto(desktop)
            page.get_by_label("Institution name").fill("Upgrade from 0.2.0")
            page.get_by_role("button", name="Save setup").click()
            page.get_by_role("link", name="Open operator console").click()
            page.get_by_role("main").get_by_role("link", name="Move from Vimeo", exact=True).click()
            page.get_by_role("button", name="Preview transfer").click()
            page.wait_for_function("document.querySelector('#status').textContent.startsWith('inventoried')")
            page.get_by_role("button", name="Transfer privately").click()
            page.wait_for_function("document.querySelector('#status').textContent.startsWith('transferred')")
            browser.close()
        keys = json.loads((home / "operator.json").read_text())
        auth = {"Authorization": "Bearer " + keys["operator"]}
        response = requests.get(base + "/api/screening-copies", headers=auth, timeout=10)
        response.raise_for_status()
        copy = next(work for work in response.json() if work["title"] == "Exhibition cut")
        response = requests.post(
            base + "/api/grants", headers=auth, timeout=10,
            json=dict(work=copy["work"], version=copy["version"], origin=venue,
                      starts=time.time() - 1, ends=time.time() + 900,
                      audience="Members", agreement="0.2.0 upgrade rehearsal"),
        )
        response.raise_for_status()
        grant = response.json()
        destination = "https://station.example/videos/embed/fixture"
        requests.put(
            base + "/api/routes/meeting/baseline", headers=auth, timeout=10,
            json=dict(revision="one", destination=destination, public_authorized=True),
        ).raise_for_status()
        requests.put(
            base + "/api/policy/moderation", headers=auth, timeout=10,
            json={"required": True},
        ).raise_for_status()
        requests.post(
            base + "/desktop/api/quit", timeout=10,
            headers={"Authorization": "Bearer " + desktop.split("#")[1]},
        ).raise_for_status()
        proc.wait(timeout=20)
        return dict(grant=grant, copy=copy, route="/embed/meeting/baseline", destination=destination)
    finally:
        if proc.poll() is None:
            import psutil

            for child in psutil.Process(proc.pid).children(recursive=True):
                child.terminate()
            proc.terminate()
            proc.wait()


class Museum(BaseHTTPRequestHandler):
    def do_GET(self):
        data = (
            '<iframe title="Screening" src="' + self.server.embed + '"></iframe>'
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


with tempfile.TemporaryDirectory() as tmp, ExitStack() as setup:
    root = Path(tmp)
    push_fixture = None
    focused_env = {}
    if args.webinar_mail_only:
        from installed_webinar_mail import check_webinar_mail, webinar_relay

        focused_env, mail_relay = setup.enter_context(webinar_relay(root))
    if args.organization_analytics_only:
        from installed_organization_analytics import check_organization_analytics, reporting_workspace

        focused_env, remote = setup.enter_context(reporting_workspace(root))
    if args.visual_highlights_only:
        from installed_visual_highlights import check_visual_highlights, visual_model_fixture

        focused_env, model = setup.enter_context(visual_model_fixture())
    if args.ai_usage_only:
        from installed_ai_usage import ai_usage_model_fixture

        focused_env, usage_model = setup.enter_context(ai_usage_model_fixture())
    if args.review_push:
        from installed_review_push import check_review_push, push_receiver

        push_fixture = setup.enter_context(push_receiver(root))
    replacement = generate_replacement(root / "replacement.mp4")
    caption_video = speech_video(args.caption_speech, root / "caption-speech.mp4") if args.caption_speech else None
    if not (args.analytics_only or args.discovery_only or args.audience_accounts_only or args.audio_tracks_only
            or args.team_only or args.cutover_only or args.library_batch_only or args.panorama_only
            or args.event_setup_only or args.caption_generation_only or args.parity_journeys_only
            or args.webinar_mail_only or args.organization_analytics_only or args.visual_highlights_only
            or args.portable_presets_only or args.unified_presets_only or args.organization_flows_only or args.ai_usage_only):
        editor_master = root / "editor-master.mp4"
        editor_fixture(editor_master)
        timeline_green, timeline_music = timeline_fixtures(root)
        review_update = generate_replacement(root / "review-update.mp4", width=192)
    src = build_server(root / "fixture")
    source = serve(src)
    museum = ThreadingHTTPServer(("127.0.0.1", 0), Museum)
    venue = serve(museum)
    try:
        baselines = [None, "0.1.0"]
        if args.windows_baseline_setup:
            baselines.append("0.2.0")
        for version in baselines:
            if args.only and args.only != (version or "fresh"):
                continue
            first_use_accessibility = None
            target = "source" if args.source else "installed"
            print(f"Running {target} rehearsal ({version or 'fresh'})", flush=True)
            upgrade = version is not None
            home = root / ("upgrade-" + version if upgrade else "new")
            if version == "0.2.0":
                prior = prepare_previous_windows(home, source, venue)
            elif version == "0.1.0":
                subprocess.run(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("prepare_upgrade.py")),
                        str(args.baseline.resolve()),
                        str(home),
                        source,
                        venue,
                    ],
                    check=True,
                )
                prior = json.loads((root / "upgrade-proof-private.json").read_text())
            if upgrade:
                prior_hashes = {
                    f.name: hashlib.sha256(f.read_bytes()).hexdigest()
                    for f in (home / "collection/objects").iterdir()
                }
                prior_keys = (home / "operator.json").read_bytes()
            if args.windows_setup:
                install_windows(args.windows_setup, home)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            base = f"http://127.0.0.1:{port}"
            analytics_env = {"CUEPORCH_ANALYTICS_PROXIES": PROXY_ADDRESS} if args.analytics_region_proxy else {}
            candidate_env = dict(
                os.environ,
                CUEPORCH_DESKTOP_PORT=str(port),
                CUEPORCH_OPERATOR_KEYS=json.dumps({"Second operator": "fixture-distinct-operator-key"}),
                CUEPORCH_SIMULATOR=source,
            ) | (push_fixture["env"] if push_fixture else {}) | analytics_env | focused_env
            proc = start_candidate(home, candidate_env)
            try:
                desktop = wait_for_desktop(proc, home)
                with sync_playwright() as pw:
                    browser = chromium(pw, args=["--enable-unsafe-swiftshader"] if args.panorama_only else None)
                    page = browser.new_page()
                    page.goto(desktop)
                    setup_seconds = None
                    if not upgrade:
                        first_use_accessibility = check_first_use_accessibility(
                            page, desktop, home / "operator.json"
                        )
                        setup_seconds = first_use_accessibility["setup_seconds"]
                    else:
                        page.get_by_role("link", name="Open operator console").click()
                        page.get_by_role("main").get_by_role("link", name="Move from Vimeo", exact=True).click()
                    if (args.webinar_mail_only or args.organization_analytics_only or args.visual_highlights_only
                            or args.portable_presets_only or args.unified_presets_only or args.organization_flows_only or args.ai_usage_only):
                        keys = json.loads((home / "operator.json").read_text(encoding="utf8"))
                        if args.webinar_mail_only:
                            results.append(dict(webinar_mail=check_webinar_mail(browser, base, keys["operator"], mail_relay)))
                            from installed_authenticator import check_email_fallback

                            with browser.new_context() as fallback_account:
                                results.append(dict(authenticator_email_fallback=check_email_fallback(
                                    browser, base, mail_relay, fallback_account)))
                        elif args.organization_analytics_only:
                            results.append(dict(organization_analytics=check_organization_analytics(
                                browser, base, keys["operator"], remote)))
                        elif args.organization_flows_only:
                            from installed_organization_flows import check_desktop_organization_flows

                            results.append(dict(desktop_organization=check_desktop_organization_flows(
                                browser, page, base, home, desktop)))
                        elif args.portable_presets_only:
                            results.append(dict(portable_presets=rehearse_portable_presets(
                                browser, base, home, candidate_env, keys["operator"])))
                        elif args.unified_presets_only:
                            from installed_unified_presets import check_unified_presets

                            results.append(dict(unified_presets=check_unified_presets(
                                browser, base, {"Authorization": "Bearer " + keys["operator"]})))
                        elif args.ai_usage_only:
                            from installed_ai_usage import check_ai_usage

                            results.append(dict(ai_usage=check_ai_usage(
                                browser, base, keys["operator"], root, usage_model)))
                        else:
                            results.append(dict(visual_highlights=check_visual_highlights(
                                browser, base, keys["operator"], root, model)))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if not upgrade and not args.caption_generation_only:
                        keys = json.loads((home / "operator.json").read_text(encoding="utf8"))
                        approval_steps = check_approval_controls(browser, base, keys["operator"])
                        results.append(dict(approval_controls_default_off_and_switchable=approval_steps))
                        if args.audience_accounts_only:
                            home_context = browser.new_context()
                            try:
                                auth = {"Authorization": "Bearer " + keys["operator"]}
                                before = requests.get(base + "/api/library", headers=auth, timeout=10)
                                before.raise_for_status()
                                assert not before.json()
                                empty_home = check_empty_operator_home(home_context.new_page(), base, keys["operator"])
                                after = requests.get(base + "/api/library", headers=auth, timeout=10)
                                after.raise_for_status()
                                assert not after.json()
                                results[-1]["first_use_sample"] = dict(empty_home, library_unchanged=True)
                            finally:
                                home_context.close()

                    if args.caption_generation_only:
                        keys = json.loads((home / "operator.json").read_text(encoding="utf8"))
                        auth = {"Authorization": "Bearer " + keys["operator"]}
                        results.append(dict(generated_captions=check_caption_generation(
                            page, browser, base, auth, caption_video,
                        )))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    start_preview = time.monotonic()
                    page.get_by_role("button", name="Preview transfer").click()
                    page.wait_for_function(
                        "document.querySelector('#status').textContent.startsWith('inventoried')"
                    )
                    inventory_preview_seconds = time.monotonic() - start_preview
                    assert page.locator("#rows tr").count() == 3
                    timings = []
                    for _ in range(2):
                        start = time.monotonic()
                        with page.expect_response(
                            lambda r: r.request.method == "POST"
                            and r.url.endswith("/api/migration")
                            and r.status == 202
                        ) as response_info:
                            page.get_by_role("button", name="Transfer privately").click()
                        assert response_info.value.status == 202
                        page.wait_for_function(
                            "document.querySelector('#status').textContent.startsWith('transferred')"
                        )
                        timings.append(time.monotonic() - start)
                    first_transfer_seconds = timings[0]
                    repeat_transfer_seconds = timings[1]
                    keys = json.loads((home / "operator.json").read_text())
                    auth = {"Authorization": "Bearer " + keys["operator"]}
                    works = requests.get(base + "/api/library", headers=auth).json()
                    assert len(works) == 3 and len({w["id"] for w in works}) == 3
                    showcase_transfer = check_transferred_showcase(page, base, auth, works)
                    assert sum(w["quality"] == "owner file needed" for w in works) == 1
                    library_result = check_folders(page, base, auth, works)
                    copy = next(
                        w
                        for w in requests.get(
                            base + "/api/screening-copies", headers=auth
                        ).json()
                        if w["title"] == "Exhibition cut"
                    )
                    if upgrade:
                        assert (
                            prior["copy"] == copy
                            and prior_keys == (home / "operator.json").read_bytes()
                        )
                        assert all(
                            hashlib.sha256(
                                (home / "collection/objects" / k).read_bytes()
                            ).hexdigest()
                            == v
                            for k, v in prior_hashes.items()
                        )
                        assert (
                            requests.get(
                                base + prior["route"], allow_redirects=False
                            ).headers["Location"]
                            == prior["destination"]
                        )
                        assert requests.get(base + "/api/policy", headers=auth).json()[
                            "moderation"
                        ]
                        grant = prior["grant"]
                    else:
                        response = requests.post(
                            base + "/api/grants",
                            headers=auth,
                            json=dict(
                                work=copy["work"],
                                version=copy["version"],
                                origin=venue,
                                starts=time.time() - 1,
                                ends=time.time() + 900,
                                audience="viewers",
                                agreement="Rehearsal",
                            ),
                        )
                        response.raise_for_status()
                        grant = response.json()
                    url = base + "/api/grants/" + grant["id"] + "/session"
                    assert requests.post(url).status_code == 403
                    sess = requests.post(
                        url,
                        headers={
                            "Authorization": "Bearer " + grant["exhibitor_secret"]
                        },
                    )
                    sess.raise_for_status()
                    museum.embed = base + sess.json()["embed"]
                    page.goto(venue)
                    frame = page.frame_locator("iframe")
                    width = frame.locator("video").evaluate(
                        "async v=>{v.muted=true;await v.play();return v.videoWidth}"
                    )
                    assert width > 0
                    if args.panorama_only:
                        panorama = check_panorama(page, browser, base, auth, museum, venue, replacement)
                        migration = check_migrated_privacy(page, browser, base, auth, src, museum, venue)
                        panorama.update(check_imported_video_details(base, auth))
                        results.append(dict(panorama=panorama, migrated_playback_width=width, cutover=migration))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.library_batch_only:
                        batches = check_bulk_library(page, base, auth, replacement)
                        results.append(dict(library=library_result, library_batches=batches, migrated_playback_width=width))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.parity_journeys_only:
                        try:
                            journey = check_four_role_journey(pw, browser, base, home, auth, root)
                            section2 = check_section2_navigation_activity(pw, browser, base, home, auth, root)
                            results.append(dict(
                                upgrade=upgrade,
                                baseline=version,
                                installed_four_role_journey=journey,
                                section2_navigation_help_activity=section2,
                            ))
                            shut_down(proc, base, desktop, home)
                            save_report()
                        finally:
                            browser.close()
                            stop_candidate(proc)
                        continue
                    if args.team_only or args.cutover_only:
                        resource_disposition = None
                        if args.cutover_only:
                            resource_url = base + "/api/migration/resources.csv"
                            assert requests.get(resource_url, timeout=10).status_code == 403
                            report = requests.get(resource_url, headers=auth, timeout=10)
                            report.raise_for_status()
                            assert "no-store" in report.headers["Cache-Control"]
                            video_rows = [row for row in csv.DictReader(io.StringIO(report.text))
                                          if row["resource"] == "video"]
                            assert len(video_rows) == 3
                            assert {row["destination_id"] for row in video_rows} == {work["id"] for work in works}
                            states = sorted(row["state"] for row in video_rows)
                            assert states == ["local playback ready", "local playback ready", "not playable"]
                            resource_disposition = dict(operator_only=True, checked_video_rows=len(video_rows),
                                                        playback_states=states)
                        team, contributor_email = check_team_accounts(page, browser, base, auth, replacement, copy)
                        results.append(dict(upgrade=upgrade, baseline=version, inventory=3, missing_media=1,
                                            repeat_ids_unique=True, anonymous_denied=True, playback_width=width,
                                            setup_seconds=setup_seconds, team=team,
                                            inventory_preview_seconds=inventory_preview_seconds,
                                            first_transfer_seconds=first_transfer_seconds,
                                            repeat_transfer_seconds=repeat_transfer_seconds))
                        if args.cutover_only:
                            results[-1]["transfer_resource_disposition"] = resource_disposition
                            results[-1]["cutover"] = check_migrated_privacy(page, browser, base, auth, src, museum, venue)
                            results[-1]["seller_exports"] = check_seller_exports(base, auth)
                            recovery = prepare_recovery(base, auth, contributor_email)
                            results[-1]["workspaces"] = rehearse_workspace_switch(
                                page, browser, base, home, candidate_env, auth, contributor_email, copy["work"], recovery[0],
                                source, museum, venue,
                            )
                            files = check_file_links(page, browser, base, auth, venue, root, recovery[1], copy["work"])
                            rendition_link = files.pop("migrated_video_link")
                            results[-1]["file_links"] = files
                            inventory = requests.get(base + "/api/library", headers=auth, timeout=10)
                            inventory.raise_for_status()
                            recovery += ({work["id"] for work in inventory.json()}, rendition_link)
                        if args.cutover_only:
                            src.live_event_fixture = True
                            src.event_unsupported_schedule = dict(
                                start_time="2030-01-07T10:00:00-07:00",
                                end_time="2030-01-07T11:00:00-07:00",
                                time_zone="America/Denver", rrule="FREQ=HOURLY;INTERVAL=6",
                            )
                            try:
                                from installed_vimeo_events import check_vimeo_event_reconstruction

                                page.goto(base + "/operator/migration")
                                page.get_by_role("button", name="Preview transfer").click()
                                expect(page.locator("#status")).to_have_text("inventoried", timeout=30_000)
                                results[-1]["vimeo_event_reconstruction"] = check_vimeo_event_reconstruction(
                                    page, base, auth,
                                )
                            finally:
                                src.live_event_fixture = False
                                src.event_unsupported_schedule = None
                        shut_down(proc, base, desktop, home)
                        if args.cutover_only:
                            isolated_restore_started = time.monotonic()
                            results[-1]["recovery"] = rehearse_account_restore(
                                browser, base, home, candidate_env, auth, contributor_email, copy["work"], recovery, museum, venue,
                            )
                            results[-1]["isolated_restore_seconds"] = round(time.monotonic() - isolated_restore_started, 3)
                        browser.close()
                        save_report()
                        continue
                    if args.discovery_only or args.audience_accounts_only:
                        discovery = check_discovery(page, browser, base, auth, replacement)
                        audience = check_audience_accounts(browser, base, auth, replacement) if args.audience_accounts_only else None
                        results.append(dict(upgrade=upgrade, baseline=version, inventory=3,
                                            missing_media=1, repeat_ids_unique=True, anonymous_denied=True,
                                            playback_width=width, setup_seconds=setup_seconds, discovery=discovery))
                        if audience is not None:
                            results[-1]["audience_accounts"] = audience
                            results[-1]["audience_collections"] = check_audience_collections(browser, base, auth, replacement)
                            results[-1]["audience_comments"] = check_audience_comments(browser, base, auth, replacement)
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.audio_tracks_only:
                        audio = check_audio_tracks(page, browser, base, auth, museum, venue, replacement)
                        results.append(dict(upgrade=upgrade, baseline=version, inventory=3,
                                            missing_media=1, repeat_ids_unique=True, anonymous_denied=True,
                                            playback_width=width, setup_seconds=setup_seconds, audio=audio))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.analytics_only:
                        if args.analytics_captions:
                            imported = next(work["id"] for work in works if work["title"] == "Station meeting")
                            types = requests.get(f"{base}/api/library/work/{imported}/languages", headers=auth, timeout=10)
                            types.raise_for_status()
                            assert any(track["language"] == "en" and track["kind"] == "subtitles"
                                       for track in types.json()["tracks"])
                        advanced = check_advanced_analytics(page, browser, base, auth, museum, venue, replacement,
                                                            verify_region=args.analytics_region_proxy,
                                                            verify_bandwidth=args.analytics_bandwidth,
                                                            verify_unique=args.analytics_unique,
                                                            verify_captions=args.analytics_captions)
                        if args.analytics_captions:
                            advanced["caption_usage"]["vimeo_track_type_preserved"] = True
                        if args.analytics_community:
                            advanced["community"] = check_community_analytics(page, browser, base, auth, replacement,
                                                                            home / "institution.sqlite")
                        results.append(dict(upgrade=upgrade, baseline=version, inventory=3,
                                            missing_media=1, repeat_ids_unique=True, anonymous_denied=True,
                                            playback_width=width, setup_seconds=setup_seconds,
                                            advanced_analytics=advanced))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.catalog_scale_only:
                        from installed_catalog_scale import prepare_scale_catalog, check_catalog_scale
                        shut_down(proc, base, desktop, home)
                        ids = prepare_scale_catalog(home)
                        proc = start_candidate(home, candidate_env)
                        desktop = wait_for_desktop(proc, home)
                        scale = check_catalog_scale(page, base, auth, ids)
                        results.append(dict(catalog_scale=scale, migrated_playback_width=width))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.editor_design_only:
                        from installed_editor_design import check_editor_design
                        design = check_editor_design(page, base, auth, root / 'editor-design')
                        results.append(dict(editor_design=design, migrated_playback_width=width))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.creator_only:
                        recording = check_recording(pw, base, auth, timeline_green)
                        if args.caption_speech:
                            recording["voice_prompter"] = check_voice_prompter(pw, base, auth, args.caption_speech)
                        timeline = check_timeline(page, browser, base, auth, editor_master, timeline_green, timeline_music,
                                                  home / "institution.sqlite")
                        results.append(dict(recording=recording, timeline=timeline, migrated_playback_width=width))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.brand_kits_only:
                        timeline = check_timeline(page, browser, base, auth, editor_master, timeline_green, timeline_music,
                                                  home / "institution.sqlite")
                        brands = check_brand_kits(page, browser, base, auth, home, timeline_green)
                        studio = check_studio_brand_kits(page, base, auth, pw, args.caption_speech)
                        results.append(dict(timeline=timeline, brand_kits=brands, studio_brand_kits=studio,
                                            migrated_playback_width=width))
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    if args.event_setup_only:
                        results.append(dict(event_calendar=check_event_calendar(page, base, auth),
                                            event_chat=check_event_chat(page, browser, base, auth),
                                            event_engagement=check_event_engagement(page, browser, base, auth),
                                            event_setup=check_event_setup(page, base, auth),
                                            event_embed_policy=check_event_embed_policy(page, browser, base, auth, museum, venue),
                                            restricted_events=check_restricted_events(page, browser, base, auth, museum, venue),
                                            migrated_playback_width=width))
                        if args.analytics_region_proxy:
                            results[-1]["event_regions"] = check_event_regions(page, browser, base, auth)
                        browser.close()
                        shut_down(proc, base, desktop, home)
                        save_report()
                        continue
                    versions_result = check_versions(
                        page, base, auth, copy, grant, venue, museum.embed, replacement,
                    )
                    review_result = check_review_links(page, base, auth, copy, review_update)
                    review_result.update(check_review_defaults(
                        page, base, auth, copy, keys["creator"], replacement,
                    ))
                    if push_fixture:
                        review_result["device_push"] = check_review_push(browser, base, auth, copy["work"], push_fixture)
                    card_result, download_url = check_cards(
                        page, base, auth, home / "institution.sqlite",
                        next(w for w in works if w["title"] == "Station meeting"),
                    )
                    upload_result = check_uploads(page, base, auth, replacement)
                    privacy_result = check_privacy(page, browser, base, auth, museum, venue)
                    privacy_defaults = check_privacy_defaults(page, browser, base, auth, replacement)
                    folder_privacy = check_folder_privacy(page, browser, base, auth, replacement)
                    details = check_video_details(page, browser, base, auth)
                    workspace = check_workspace(page, browser, base, auth, home / "institution.sqlite")
                    embed_builder = check_embed_builder(page, browser, base, auth)
                    appearance = check_appearance(page, browser, base, auth)
                    languages = check_languages(page, browser, base, auth, home / "collection")
                    viewer_locales = check_viewer_locales(browser, base)
                    generated = check_caption_generation(page, browser, base, auth, caption_video) if caption_video else None
                    chapters = check_chapters(
                        page, browser, base, auth, source, museum, venue, replacement,
                        next(work["id"] for work in works if work["title"] == "Station meeting"),
                    )
                    presentation = check_presentation(page, browser, base, auth, museum, venue, replacement)
                    ratings = check_ratings(page, browser, base, auth, replacement)
                    registration = check_registration(page, browser, base, auth, museum, venue, replacement)
                    analytics = check_analytics(page, browser, base, auth, museum, venue, replacement)
                    advanced_analytics = check_advanced_analytics(page, browser, base, auth, museum, venue, replacement,
                                                                  verify_region=args.analytics_region_proxy,
                                                                  verify_bandwidth=args.analytics_bandwidth,
                                                                  verify_unique=args.analytics_unique,
                                                                  verify_captions=args.analytics_captions)
                    editing = check_editing(page, browser, base, auth, home / "collection", editor_master)
                    recording = check_recording(pw, base, auth, timeline_green)
                    if args.caption_speech:
                        recording["voice_prompter"] = check_voice_prompter(pw, base, auth, args.caption_speech)
                    timeline = check_timeline(
                        page, browser, base, auth, editor_master, timeline_green, timeline_music,
                        home / "institution.sqlite",
                    )
                    showcases = check_showcases(page, browser, base, auth, museum, venue, editor_master)
                    event_calendar = check_event_calendar(page, base, auth)
                    event_chat = check_event_chat(page, browser, base, auth)
                    event_engagement = check_event_engagement(page, browser, base, auth)
                    event_setup = check_event_setup(page, base, auth)
                    event_embed_policy = check_event_embed_policy(page, browser, base, auth, museum, venue)
                    restricted_events = check_restricted_events(page, browser, base, auth, museum, venue)
                    event_regions = check_event_regions(page, browser, base, auth) if args.analytics_region_proxy else None
                    trash_result = check_private(
                        page, base, auth, home / "institution.sqlite", copy["work"], grant, museum.embed,
                        download_url,
                    )
                    migrated_privacy = check_migrated_privacy(page, browser, base, auth, src, museum, venue)
                    details.update(check_imported_video_details(base, auth))
                    batches = check_bulk_library(page, base, auth, replacement)
                    installed_four_role_journey = check_four_role_journey(pw, browser, base, home, auth, root)
                    section2_navigation_help_activity = check_section2_navigation_activity(
                        pw, browser, base, home, auth, root,
                    )
                    governance = check_governance_matrix(
                        page, browser, base, auth, replacement, home=home, desktop=desktop,
                    )
                    from installed_unified_presets import check_unified_presets

                    unified_presets = check_unified_presets(browser, base, auth)
                    with replacement.open("rb") as stream:
                        tour_upload = requests.post(
                            base + "/api/library/uploads",
                            headers=auth,
                            timeout=30,
                            data={"upload_id": uuid4().hex},
                            files={"file": ("Workspace tour.mp4", stream, "video/mp4")},
                        )
                    tour_upload.raise_for_status()
                    workspace_tours = check_workspace_tour(
                        browser, base, auth, tour_upload.json()["id"],
                    )
                    browser.close()
                    results.append(
                        dict(
                            upgrade=upgrade,
                            baseline=version,
                            inventory=3,
                            missing_media=1,
                            repeat_ids_unique=True,
                            playback_width=width,
                            anonymous_denied=True,
                            library=library_result,
                            library_batches=batches,
                            card_actions=card_result,
                            video_versions=versions_result,
                            review_links=review_result,
                            recently_deleted=trash_result,
                            library_uploads=upload_result,
                            library_privacy=privacy_result,
                            privacy_defaults=privacy_defaults,
                            folder_privacy=folder_privacy,
                            migrated_privacy=migrated_privacy,
                            video_details=details, workspace=workspace, embed_builder=embed_builder, appearance=appearance,
                            languages=languages, generated_captions=generated, chapters=chapters,
                            viewer_locales=viewer_locales,
                            presentation=presentation, ratings=ratings, registration=registration,
                            analytics=analytics,
                            advanced_analytics=advanced_analytics,
                            editing=editing,
                            recording=recording,
                            timeline=timeline,
                            showcases=showcases | showcase_transfer,
                            event_calendar=event_calendar,
                            event_chat=event_chat,
                            event_engagement=event_engagement,
                            event_setup=event_setup,
                            event_embed_policy=event_embed_policy,
                            restricted_events=restricted_events,
                            event_regions=event_regions,
                            installed_four_role_journey=installed_four_role_journey,
                            section2_navigation_help_activity=section2_navigation_help_activity,
                            governance=governance,
                            unified_presets=unified_presets,
                            workspace_tours=workspace_tours,
                        )
                    )
                shut_down(proc, base, desktop, home)
                save_report()
            finally:
                stop_candidate(proc)
    finally:
        src.shutdown()
        src.server_close()
        museum.shutdown()
        museum.server_close()
