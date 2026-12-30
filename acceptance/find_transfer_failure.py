"""One-off: run the CuePorch Vimeo move many times and keep the evidence of each failed transfer.

Not a judge. It installs the public release once, then repeats: fresh practice source, fresh data
folder, the judge's own source read, the judge's own browser move. It writes one JSON line per round.
"""
import argparse
import collections
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import first_video_walk as walk_judge
import lose_nothing as judge


def tcp_numbers():
    text = subprocess.run(["netsh", "int", "ipv4", "show", "tcpstats"], capture_output=True, text=True).stdout
    wanted = ("Active Opens", "Passive Opens", "Attempts Failed", "Established Resets", "Currently Established")
    found = {}
    for line in text.splitlines():
        for name in wanted:
            if line.strip().startswith(name) and name not in found:
                digits = re.findall(r"\d+", line)
                if digits:
                    found[name] = int(digits[-1])
    return found


def tcp_rows():
    text = subprocess.run(["netstat", "-an", "-p", "tcp"], capture_output=True, text=True).stdout
    states = collections.Counter(line.split()[-1] for line in text.splitlines() if line.strip().startswith("TCP"))
    return dict(states)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--version", default="1.0.0")
    p.add_argument("--expect-sha256", required=True)
    p.add_argument("--rounds", type=int, default=30)
    p.add_argument("--extra-videos", type=int, default=250)
    p.add_argument("--out", type=Path, default=Path("rounds.jsonl"))
    args = p.parse_args()
    app = Path(os.environ["LOCALAPPDATA"]) / "Programs/ForkCommons/CuePorch"
    if app.exists() or walk_judge.registered_install():
        print("NOT CLEAN: CuePorch is already here")
        return 2
    evidence = args.out.parent / "evidence"
    evidence.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="cueporch-walk-"))
    name = f"CuePorch-{args.version}-Windows-x64-Setup.exe"
    setup, sums = work / name, work / "SHA256SUMS.txt"
    installed = False
    facts = dict(
        dynamic_ports=subprocess.run(["netsh", "int", "ipv4", "show", "dynamicport", "tcp"],
                                     capture_output=True, text=True).stdout.strip(),
        timed_wait=subprocess.run(["reg", "query", r"HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters",
                                   "/v", "TcpTimedWaitDelay"], capture_output=True, text=True).stdout.strip()
        or "TcpTimedWaitDelay is not set (Windows default)")
    with args.out.open("a", encoding="utf8") as out:
        def write(row):
            out.write(json.dumps(row) + "\n")
            out.flush()
            print(json.dumps({k: v for k, v in row.items() if k not in ("tail", "server_errors")}), flush=True)

        write(dict(facts=facts))
        try:
            walk_judge.fetch(f"{walk_judge.RELEASES}/v{args.version}/SHA256SUMS.txt", sums)
            walk_judge.fetch(f"{walk_judge.RELEASES}/v{args.version}/{name}", setup)
            actual = walk_judge.sha256(setup)
            if actual != walk_judge.published_hash(sums, name) or actual != args.expect_sha256.lower():
                raise RuntimeError("The download does not match the reviewed hash")
            import imageio_ffmpeg
            from demo_source import build_server

            tools = work / "tools"
            tools.mkdir()
            shutil.copy(imageio_ffmpeg.get_ffmpeg_exe(), tools / "ffmpeg.exe")
            os.environ["PATH"] = str(tools) + os.pathsep + os.environ["PATH"]
            installed = True
            if subprocess.Popen([str(setup), *walk_judge.QUIET]).wait(timeout=600) != 0:
                raise RuntimeError("Setup failed")

            for number in range(1, args.rounds + 1):
                row = dict(round=number, started=time.strftime("%H:%M:%S"), marks={})
                zero = time.monotonic()

                def mark(name):
                    row["marks"][name] = round(time.monotonic() - zero, 1)
                folder = work / f"r{number}"
                home = folder / "library"
                folder.mkdir()
                process = desktop = rehearsal = None
                log = collections.deque(maxlen=300)
                counts = collections.Counter()
                errors = []
                peak = {}
                stop = threading.Event()
                output = evidence / f"round{number}-cueporch-output.txt"
                try:
                    rehearsal = build_server(folder / "fixture", version_fixture=True, audio_fixture=True,
                                             distinct_media=True)
                    for part in ("folder_fixture", "channel_fixture", "group_fixture", "viewer_comments_fixture",
                                 "profile_fixture", "catalog_fixture", "chapter_picture_fixture", "live_event_fixture"):
                        setattr(rehearsal, part, True)
                    rehearsal.privacy_fixture = "initial"
                    rehearsal.privacy_domain = "station.example"
                    rehearsal.extra_inventory_count = args.extra_videos
                    rehearsal.extra_inventory_media = True

                    def record(handler, form, *values):
                        counts["requests"] += 1
                        log.append(f"{time.time():.3f} {handler.client_address[1]} " + (form % values))

                    rehearsal.RequestHandlerClass.log_message = record

                    def handler_failed(request, client):
                        errors.append(f"{time.time():.3f} {client} " + traceback.format_exc()[-1500:])

                    rehearsal.handle_error = handler_failed
                    threading.Thread(target=rehearsal.serve_forever, daemon=True).start()
                    api = f"http://127.0.0.1:{rehearsal.server_port}"
                    environment = dict(os.environ, CUEPORCH_SIMULATOR=api)

                    mark("source_built")
                    before = tcp_numbers()
                    mark("netstat")
                    vimeo = judge.Vimeo(api, "cueporch-fixture")
                    source = judge.source_ledger(vimeo)
                    mark("ledger")
                    judge.source_more(vimeo, source)
                    mark("more")
                    for video in source["videos"]:  # the judge hashes every offered file before or after the move
                        if video["best"]:
                            vimeo.digest_or_none(video["best"]["link"])
                    mark("hashed")
                    row["judge_requests"] = counts["requests"]
                    row["rows_after_judge_read"] = tcp_rows()

                    with socket.socket() as sock:
                        sock.bind(("127.0.0.1", 0))
                        port = sock.getsockname()[1]
                    environment["CUEPORCH_DESKTOP_PORT"] = str(port)
                    with output.open("wb") as sink:
                        process = subprocess.Popen([str(app / "CuePorch.exe"), "--data", str(home), "--headless"],
                                                   env=environment, stdout=sink, stderr=subprocess.STDOUT)
                        desktop = walk_judge.wait_for_desktop(process, home)
                        mark("app_up")

                        def key():
                            return json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]

                        def sample():
                            while not stop.wait(5):
                                rows = tcp_rows()
                                if sum(rows.values()) > sum(peak.values()):
                                    peak.clear()
                                    peak.update(rows)

                        threading.Thread(target=sample, daemon=True).start()
                        at_move = counts["requests"]
                        clock = time.monotonic()
                        try:
                            judge.move_in_browser(desktop, key)
                            row["result"] = "transferred"
                        except Exception as error:
                            row["result"] = f"{type(error).__name__}: {error}"[:400]
                            row["failed_at"] = f"{time.time():.3f}"
                        row["move_seconds"] = round(time.monotonic() - clock, 2)
                        mark("moved")
                        row["cueporch_requests"] = counts["requests"] - at_move
                        stop.set()
                        after = tcp_numbers()
                        row["tcp_delta"] = {k: after.get(k, 0) - before.get(k, 0) for k in after}
                        row["peak_rows"] = dict(peak)
                        row["server_error_count"] = len(errors)
                        if row["result"] != "transferred":
                            row["tail"] = list(log)[-60:]
                            row["server_errors"] = errors[-5:]
                            for item in home.rglob("*.json"):  # small status files only
                                if item.stat().st_size < 20000 and ("transfer" in item.name or "progress" in item.name):
                                    shutil.copy(item, evidence / f"round{number}-{item.name}")
                except Exception as error:
                    row["result"] = "ROUND BROKE: " + f"{type(error).__name__}: {error}"[:400]
                    row["trace"] = traceback.format_exc()[-1500:]
                finally:
                    stop.set()
                    try:
                        if process is not None:
                            if desktop:
                                walk_judge.quit_app(desktop, process)
                            walk_judge.kill_tree(process)
                    except Exception as error:
                        row["stop_problem"] = str(error)[:200]
                    if rehearsal is not None:
                        rehearsal.shutdown()
                        rehearsal.server_close()
                    mark("stopped")
                    time.sleep(2)
                    shutil.rmtree(folder, ignore_errors=True)
                    mark("removed")
                    if row.get("result") == "transferred" and output.exists():
                        output.unlink()
                write(row)
        finally:
            if installed:
                uninstaller = app / "unins000.exe"
                if uninstaller.is_file():
                    subprocess.run([str(uninstaller), *walk_judge.QUIET], timeout=600)
                deadline = time.monotonic() + 90
                while (app.exists() or walk_judge.registered_install()) and time.monotonic() < deadline:
                    time.sleep(0.5)
            shutil.rmtree(work, ignore_errors=True)
            write(dict(done=True, app_left=app.exists(), temp_left=work.exists()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
