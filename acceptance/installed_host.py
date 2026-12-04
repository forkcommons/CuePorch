"""Use the installed desktop to connect a real host and publish an eligible Vimeo import."""

import argparse, json, os, re, socket, subprocess, tempfile, threading, time
from contextlib import ExitStack
from pathlib import Path
from cueporch import checksum
import requests
from playwright.sync_api import expect, sync_playwright
from browser import chromium
from demo_source import build_server
from operator_walkthrough import walkthrough
from installed_trash import check_hosted, designate_public_record
from installed_cards import check_hosted_cards
from installed_versions import check_hosted_versions, generate_replacement
from station_fixture import synthetic_station_package
from installed_migrated_privacy import check_hosted_handoff
from installed_languages import check_hosted_languages
from installed_interactivity import check_hosted_chapters
from installed_events import check_browser_delivery, check_live_delivery, check_program_delivery, check_registered_live, check_srt_delivery
from installed_dash_relay import check_failsafe_dash
from installed_rtmp_relay import check_backup_rtmp, check_backup_srt, check_low_rtmp, relay_fixture
from installed_live_captions import check_live_captions
from installed_library_recording import check_library_recording
from installed_event_playlist import check_event_playlist
from installed_event_waiting import check_event_waiting
from installed_event_controls import check_event_controls
from installed_event_api import check_event_api
from installed_event_attendance import check_event_attendance
from installed_event_webhooks import check_event_webhooks, webhook_receiver
from installed_live_parity import check_live_parity, live_parity_fixture
from installed_attendee_watch import check_attendee_watch
from installed_encoder_preview import check_encoder_preview
from installed_waiting_replay import check_waiting_replay
from installed_concurrent_simulcast import check_concurrent_simulcast
from installed_peer_event_report import check_peer_event_report
from installed_program_graphics import check_program_graphics
from installed_replay_captions import check_replay_captions
from installed_simulcast import check_simulcast, tls_certificate
from installed_speakers import check_speaker_delivery
from installed_studio_slides import check_studio_slides
from installed_host_recovery import check_export, check_roles
import psutil

p = argparse.ArgumentParser()
p.add_argument("launcher", type=Path)
p.add_argument("origin")
p.add_argument("report", type=Path)
p.add_argument("--setup-timeout", type=int, default=45000, help="Browser setup response timeout in milliseconds")
p.add_argument("--tested-package", type=Path, help="Bind the report to these exact installed package bytes")
p.add_argument("--package-candidate", help="Full build commit for an explicitly verified archived package")
p.add_argument("--ffmpeg-report-directory", type=Path, help="Capture FFmpeg diagnostics for local synthetic fixtures")
p.add_argument("--station-package", type=Path, help="Use an actual CivicCast cable package for review defaults acceptance")
p.add_argument("--synthetic-station-package", action="store_true", help="Generate a synthetic CivicCast cable package for station review intake")
modes = p.add_mutually_exclusive_group()
modes.add_argument("--privacy-handoff-only", action="store_true", help="Exercise public-to-private PeerTube handoff with a corrected subtitle")
modes.add_argument("--station-only", action="store_true", help="Exercise station review intake on the installed application")
modes.add_argument("--roles-and-recovery", action="store_true", help="Verify hosted role isolation and recover the original archive")
modes.add_argument("--live-rtmp-port", type=int, help="Exercise event production on an isolated local RTMP listener")
live_modes = p.add_mutually_exclusive_group()
live_modes.add_argument("--registered-event", action="store_true", help="Test an audience-registration event instead")
live_modes.add_argument("--browser-event", action="store_true", help="Test browser capture through the installed Live Studio")
live_modes.add_argument("--scenes-event", action="store_true", help="Verify live scene changes and graphics from the installed studio")
live_modes.add_argument("--event-diagnostics", action="store_true", help="Verify live DVR and actual browser relay diagnostics")
live_modes.add_argument("--event-direct-low", action="store_true", help="Verify Low-mode browser delivery with captioned host fallback")
live_modes.add_argument("--event-rtmp-relay", type=Path, metavar="MEDIAMTX", help="Verify Low-mode RTMPS with an isolated MediaMTX executable")
live_modes.add_argument("--event-backup-rtmp", type=Path, metavar="MEDIAMTX", help="Verify two independent Low-mode encoders and sticky failover")
live_modes.add_argument("--event-backup-srt", action="store_true", help="Verify separate encrypted SRT inputs and sticky failover")
live_modes.add_argument("--event-failsafe-dash", action="store_true", help="Verify delayed DASH delivery, upload interruption and protected replay")
live_modes.add_argument("--event-api", action="store_true", help="Verify scoped event API and closed registered delivery")
live_modes.add_argument("--event-attendance", action="store_true", help="Verify API enrollment and protected personal links")
live_modes.add_argument("--event-webhooks", action="store_true", help="Verify signed lifecycle notifications and recorded replay")
live_modes.add_argument("--production-parity", action="store_true",
                        help="Verify station limits, live scenes, scoped SRT and webhook rotation")
live_modes.add_argument("--event-attendee-watch", action="store_true", help="Verify opt-in attendee watch time and withdrawal")
live_modes.add_argument("--speakers-event", action="store_true", help="Verify browser guests and private speaker chat")
live_modes.add_argument("--program-graphics", action="store_true", help="Verify audience graphics in real hosted video")
live_modes.add_argument("--studio-slides", action="store_true", help="Verify PDF and PowerPoint slides in real hosted video")
live_modes.add_argument("--captions-event", action="store_true", help="Verify live captions from real encoder audio")
live_modes.add_argument("--replay-captions", action="store_true", help="Verify local captions on a hosted recording")
live_modes.add_argument("--library-replay", action="store_true", help="Verify a private Library copy of the hosted replay")
live_modes.add_argument("--replay-playlist", action="store_true", help="Verify a recurring event's watch and iframe playlist")
live_modes.add_argument("--event-waiting", action="store_true", help="Verify event poster and schedule through transition to live playback")
live_modes.add_argument("--event-controls", action="store_true", help="Verify customized live playback controls on watch and embed")
live_modes.add_argument("--encoder-preview", action="store_true", help="Verify private external RTMP and SRT previews and release")
live_modes.add_argument("--waiting-replay", action="store_true", help="Verify registered replay and live transition on the same event player")
live_modes.add_argument("--peer-event-report", action="store_true", help="Verify reports from existing events using direct PeerTube embeds")
p.add_argument("--event-bandwidth", action="store_true", help="Measure the replay and live gateway response bodies")
p.add_argument("--event-streaming-report", action="store_true", help="Verify dated event viewing in the shared reports")
live_modes.add_argument("--concurrent-simulcast", action="store_true", help="Verify 22 receivers across three installed programs")
live_modes.add_argument("--simulcast-event", action="store_true", help="Verify real RTMP and RTMPS event receivers")
p.add_argument("--caption-speech", type=Path, help="Use a spoken audio fixture for live caption acceptance")
live_modes.add_argument("--srt-event", action="store_true", help="Test encrypted SRT through the installed production controls")
live_modes.add_argument("--program-event", action="store_true", help="Test an unattended prerecorded event from installed CuePorch")
a = p.parse_args()
if a.package_candidate and (not a.tested_package or not re.fullmatch(r"[0-9a-f]{40}", a.package_candidate)):
    p.error("--package-candidate requires --tested-package and a full build commit")
if a.tested_package:
    package_receipt = json.loads(a.tested_package.with_name("package-receipt.json").read_text(encoding="utf8"))
    package_hash = checksum(a.tested_package)
    harness_commit = os.environ.get("GITHUB_SHA")
    build_commit = a.package_candidate or harness_commit
    if (package_receipt["artifact"] != a.tested_package.name or package_receipt["sha256"] != package_hash
            or package_receipt["source_dirty"] is not False or package_receipt["commit"] != build_commit
            or package_receipt["bytes"] != a.tested_package.stat().st_size):
        p.error("The tested native package does not match the expected clean build receipt")
    if a.package_candidate:
        build_tree = subprocess.check_output(["git", "rev-parse", build_commit + "^{tree}"], text=True).strip()
        if package_receipt["git_tree"] != build_tree:
            p.error("The archived package does not match the expected Git source tree")
if a.station_package and a.synthetic_station_package:
    p.error("--station-package and --synthetic-station-package are mutually exclusive")
if a.station_only and not (a.station_package or a.synthetic_station_package):
    p.error("--station-only requires --station-package or --synthetic-station-package")
if (a.registered_event or a.browser_event or a.scenes_event or a.event_diagnostics or a.event_direct_low or
        a.event_rtmp_relay or a.event_backup_rtmp or a.event_backup_srt or a.event_failsafe_dash or a.event_api or
        a.event_attendance or a.event_webhooks or a.production_parity or a.event_attendee_watch or
        a.speakers_event or a.program_graphics or a.studio_slides or
        a.captions_event or a.replay_captions or a.library_replay or a.replay_playlist or a.event_waiting or a.event_controls or
        a.waiting_replay or a.peer_event_report or a.simulcast_event or a.concurrent_simulcast or a.encoder_preview or
        a.srt_event or a.program_event) and not a.live_rtmp_port:
    p.error("Live acceptance modes require --live-rtmp-port")
if (a.captions_event or a.replay_captions) and (not a.caption_speech or not a.caption_speech.is_file()):
    p.error("Caption acceptance requires the --caption-speech audio fixture")
rtmp_sidecar = a.event_rtmp_relay or a.event_backup_rtmp
if rtmp_sidecar and not rtmp_sidecar.is_file():
    p.error("--event-rtmp-relay requires a MediaMTX executable")
if a.event_bandwidth and not a.waiting_replay:
    p.error("--event-bandwidth requires --waiting-replay")
if a.event_streaming_report and not a.waiting_replay:
    p.error("--event-streaming-report requires --waiting-replay")


def check_station_review(base, keys, package):
    operator = {"Authorization": "Bearer " + keys["operator"]}
    station = {
        "Authorization": "Bearer " + keys["station"],
        "Content-Type": "application/zip",
    }
    defaults = requests.put(
        base + "/api/review-defaults", headers=operator, timeout=10,
        json={"auto_create": True, "dark": True, "password": ""},
    )
    defaults.raise_for_status()

    def send():
        with package.open("rb") as content:
            response = requests.post(
                base + "/api/station-packages", headers=station, data=content,
                params={"kind": "meeting", "public": "false"}, timeout=20,
            )
        response.raise_for_status()
        return response.json()

    received = send()
    assert send()["work"] == received["work"]
    links = requests.get(
        f"{base}/api/library/work/{received['work']}/review-links", headers=operator, timeout=10,
    )
    links.raise_for_status()
    (review,) = links.json()
    assert review["dark"] and not review["password"]
    with sync_playwright() as pw:
        browser = chromium(pw)
        try:
            guest = browser.new_page()
            guest.goto(base + review["path"])
            expect(guest.locator("body")).to_have_class("review-dark")
            width = guest.locator("video").evaluate("async v => {v.muted = true; await v.play(); return v.videoWidth;}")
            assert width == 256
            track = guest.locator("video track[kind=captions]")
            expect(track).to_have_count(1)
            track_url = track.evaluate("el => el.src")
            assert track_url
            caption_response = guest.request.get(track_url)
            assert caption_response.ok
            caption_text = caption_response.text()
            assert caption_text.startswith("WEBVTT")
            assert "-->" in caption_text
        finally:
            browser.close()
    return {"civiccast_intake_uses_saved_review_defaults": True, "repeat_does_not_duplicate_link": True, "guest_playback_width": width, "guest_caption_vtt_checked": True}


with tempfile.TemporaryDirectory() as tmp, ExitStack() as fixtures:
    root = Path(tmp)
    home = root / "data"
    with build_server(root / "fixture") as src:
        threading.Thread(target=src.serve_forever, daemon=True).start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(
            os.environ,
            CUEPORCH_DESKTOP_PORT=str(port),
            CUEPORCH_SIMULATOR=f"http://127.0.0.1:{src.server_port}",
        )
        user = env.pop("PEERTUBE_USERNAME")
        password = env.pop("PEERTUBE_PASSWORD")
        env.pop("CUEPORCH_PEERTUBE_ORIGIN", None)
        material = tls_certificate(root) if a.simulcast_event else None
        if material:
            env["SSL_CERT_FILE"] = str(material[0])
        if a.event_webhooks:
            receiver = fixtures.enter_context(webhook_receiver(root))
            env.update(receiver[0])
        if a.production_parity:
            receiver = fixtures.enter_context(live_parity_fixture(root, env))
        if rtmp_sidecar:
            relay, relay_certificate = fixtures.enter_context(relay_fixture(root, port, rtmp_sidecar))
            env.update(relay)
        if a.ffmpeg_report_directory:
            env["FFREPORT"] = "file=ffmpeg-%t.log:level=48"
        session_file = home / "desktop-session.json"
        candidate = {}

        def launch():
            session_file.unlink(missing_ok=True)
            process = subprocess.Popen(
                [str(a.launcher.resolve()), "--data", str(home), "--headless"], env=env,
                cwd=a.ffmpeg_report_directory,
            )
            candidate["process"] = process
            for _ in range(600):
                if process.poll() is not None:
                    raise RuntimeError("Desktop startup failed")
                if session_file.is_file():
                    candidate["url"] = json.loads(session_file.read_text(encoding="utf-8"))["url"]
                    return candidate["url"].split("/desktop")[0]
                time.sleep(0.1)
            raise RuntimeError("Desktop did not publish its session within 60 seconds")

        def quit_candidate(base):
            response = requests.post(
                base + "/desktop/api/quit",
                headers={"Authorization": "Bearer " + candidate["url"].split("#", 1)[1]}, timeout=10,
            )
            response.raise_for_status()
            assert candidate["process"].wait(timeout=20) == 0, "The installed desktop did not exit cleanly"

        def restart():
            quit_candidate(base)
            return launch()

        started = time.monotonic()
        try:
            base = launch()
            url = candidate["url"]
            with sync_playwright() as pw:
                browser = chromium(pw)
                pg = browser.new_page()
                pg.goto(url)
                pg.get_by_label("Institution name").fill("Hosted rehearsal")
                pg.get_by_text("Connect a PeerTube video host", exact=True).click()
                pg.get_by_label("Video host address").fill(a.origin)
                pg.get_by_label("Publishing account").fill(user)
                pg.get_by_label("Password", exact=True).fill(password)
                with pg.expect_response(
                    lambda response: response.url == base + "/desktop/api/setup" and response.request.method == "POST",
                    timeout=a.setup_timeout,
                ) as setup:
                    pg.get_by_role("button", name="Save setup").click()
                assert setup.value.ok, f"Installed host setup returned HTTP {setup.value.status}"
                pg.get_by_role("link", name="Open operator console").wait_for(
                    timeout=45000
                )
                browser.close()
            keys = json.loads((home / "operator.json").read_text())
            evidence = {"real_peertube": True}
            if a.tested_package:
                evidence.update(execution="installed", platform=package_receipt["platform"],
                                machine=package_receipt["machine"], source_commit=package_receipt["commit"],
                                source_tree=package_receipt["git_tree"], harness_commit=harness_commit,
                                product_version=package_receipt["version"], launcher_sha256=checksum(a.launcher),
                                installer_sha256=package_hash, installer_name=a.tested_package.name)
            if a.live_rtmp_port:
                tool = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
                ffmpeg = a.launcher.resolve().parent / "service/_internal/media-tools" / tool
                if a.browser_event:
                    evidence["event_delivery"] = check_browser_delivery(base, keys)
                elif a.scenes_event:
                    evidence["event_delivery"] = check_browser_delivery(base, keys, (root, ffmpeg))
                elif a.event_diagnostics:
                    evidence["event_delivery"] = check_browser_delivery(base, keys, diagnostics=True)
                elif a.event_direct_low:
                    evidence["event_delivery"] = check_browser_delivery(base, keys, direct_low=True)
                elif a.event_api:
                    evidence["event_delivery"] = check_event_api(base, keys, ffmpeg)
                elif a.event_attendance:
                    evidence["event_delivery"] = check_event_attendance(base, keys, ffmpeg)
                elif a.event_webhooks:
                    evidence["event_delivery"] = check_event_webhooks(base, keys, ffmpeg, receiver)
                elif a.production_parity:
                    evidence["event_delivery"] = check_live_parity(base, keys, ffmpeg, receiver, restart=restart)
                elif a.event_attendee_watch:
                    evidence["event_delivery"] = check_attendee_watch(base, keys, ffmpeg)
                elif a.speakers_event:
                    evidence["event_delivery"] = check_speaker_delivery(base, keys, ffmpeg)
                elif a.program_graphics:
                    evidence["event_delivery"] = check_program_graphics(base, keys)
                elif a.studio_slides:
                    evidence["event_delivery"] = check_studio_slides(base, keys)
                elif a.replay_captions:
                    evidence["event_delivery"] = check_replay_captions(base, keys, ffmpeg, a.caption_speech.resolve())
                elif a.library_replay:
                    evidence["event_delivery"] = check_library_recording(base, keys, home, ffmpeg)
                elif a.replay_playlist:
                    evidence["event_delivery"] = check_event_playlist(base, keys, ffmpeg)
                elif a.event_waiting:
                    evidence["event_delivery"] = check_event_waiting(base, keys, ffmpeg)
                elif a.event_controls:
                    evidence["event_delivery"] = check_event_controls(base, keys, ffmpeg)
                elif a.encoder_preview:
                    evidence["event_delivery"] = check_encoder_preview(base, keys, ffmpeg, root, a.report)
                elif a.waiting_replay:
                    evidence["event_delivery"] = check_waiting_replay(base, keys, ffmpeg, verify_bandwidth=a.event_bandwidth,
                                                                     verify_streaming=a.event_streaming_report)
                elif a.peer_event_report:
                    evidence["event_delivery"] = check_peer_event_report(base, keys, home, ffmpeg)
                elif a.concurrent_simulcast:
                    evidence["event_delivery"] = check_concurrent_simulcast(base, keys, ffmpeg, root)
                elif a.simulcast_event:
                    evidence["event_delivery"] = check_simulcast(base, keys, ffmpeg, root, material)
                elif a.captions_event:
                    speech = a.caption_speech.resolve()
                    evidence["event_delivery"] = {
                        "public": check_live_captions(base, keys, ffmpeg, speech),
                        "registered": check_live_captions(base, keys, ffmpeg, speech, registered=True),
                        "password_and_registration": check_live_captions(base, keys, ffmpeg, speech, registered=True, protected=True),
                    }
                elif a.srt_event:
                    evidence["event_delivery"] = check_srt_delivery(base, keys, ffmpeg)
                elif a.event_backup_srt:
                    evidence["event_delivery"] = check_backup_srt(base, keys, ffmpeg)
                elif rtmp_sidecar:
                    inspect_relay = check_backup_rtmp if a.event_backup_rtmp else check_low_rtmp
                    evidence["event_delivery"] = inspect_relay(
                        base, keys, ffmpeg, relay["CUEPORCH_RTMP_PUBLISH_URL"], relay_certificate)
                elif a.event_failsafe_dash:
                    evidence["event_delivery"] = check_failsafe_dash(base, keys, ffmpeg, root)
                elif a.program_event:
                    evidence["event_delivery"] = check_program_delivery(base, keys, ffmpeg, root)
                elif a.registered_event:
                    evidence["event_delivery"] = check_registered_live(base, a.origin, keys, home, ffmpeg, a.live_rtmp_port)
                else:
                    evidence["event_delivery"] = check_live_delivery(base, a.origin, keys, home, ffmpeg, a.live_rtmp_port)
            elif a.roles_and_recovery:
                transfer, first = walkthrough(base, keys, started)
                evidence.update(transfer_seconds=round(transfer, 2), first_embed_seconds=round(first, 2))
                evidence["hosted_roles"] = check_roles(base, a.origin, keys, user, password)
                a.report.write_text(json.dumps(evidence, indent=2), encoding="utf8")
            elif a.privacy_handoff_only:
                transfer, first = walkthrough(base, keys, started)
                auth = {"Authorization": "Bearer " + keys["operator"]}
                jobs = requests.get(base + "/api/delivery", headers=auth, timeout=10)
                jobs.raise_for_status()
                public = next(job for job in jobs.json() if job["want_public"] and job["status"] == "playable")
                designate_public_record(base, a.origin, auth, public)
                evidence.update(transfer_seconds=round(transfer, 2), first_embed_seconds=round(first, 2))
                evidence["hosted_languages"] = check_hosted_languages(base, a.origin, keys)
                evidence["hosted_privacy_handoff"] = check_hosted_handoff(base, a.origin, keys)
            elif not a.station_only:
                transfer, first = walkthrough(base, keys, started)
                evidence.update(
                    source="three-item HTTP simulator",
                    inventory=3,
                    private_deliveries=2,
                    public_eligible=1,
                    first_embed_seconds=round(first, 2),
                    transfer_seconds=round(transfer, 2),
                    repeat_preserved_job_and_video_ids=True,
                    recently_deleted=check_hosted(base, a.origin, keys),
                    card_actions=check_hosted_cards(base, a.origin, keys),
                    video_versions=check_hosted_versions(
                        base, a.origin, keys, generate_replacement(root / "replacement.mp4"),
                    ),
                    hosted_languages=check_hosted_languages(base, a.origin, keys),
                    hosted_chapters=check_hosted_chapters(base, a.origin, keys),
                    hosted_privacy_handoff=check_hosted_handoff(base, a.origin, keys),
                )
            if a.station_package or a.synthetic_station_package:
                package = a.station_package if a.station_package else synthetic_station_package(root)
                evidence["station_review"] = check_station_review(base, keys, package)
            quit_candidate(candidate["url"].split("/desktop")[0])
            if a.roles_and_recovery:
                evidence["portable_original_recovery"] = check_export(
                    a.launcher.resolve(), home, root / "archive", keys,
                    evidence["hosted_roles"]["original_export_work"],
                    root / "fixture/meeting.mp4", env,
                )
            a.report.write_text(json.dumps(evidence, indent=2), encoding="utf8")
        except Exception:
            log = home / "service.log"
            if a.replay_captions and log.is_file():
                for detail in log.read_text(encoding="utf8", errors="replace").splitlines():
                    if "Replay caption generation failed" in detail:
                        print(detail, flush=True)
            raise
        finally:
            process = candidate.get("process")
            if process is not None and process.poll() is None:
                for child in psutil.Process(process.pid).children(recursive=True):
                    child.terminate()
                process.terminate()
                process.wait()
            src.shutdown()
