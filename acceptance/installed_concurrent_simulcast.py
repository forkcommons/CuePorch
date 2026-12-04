"""Bounded installed test of three real PeerTube inputs and 22 RTMP outputs."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

import requests

from installed_events import send_signal, wait_for_delivery
from installed_simulcast import decode, free_port, receive, size, wait_until


def check_concurrent_simulcast(base, keys, ffmpeg, root):
    now = datetime.now(timezone.utc)
    auth = {"Authorization": f"Bearer {keys['operator']}"}
    schedule = dict(timezone="UTC", repeat="days", count=2,
                    start=(now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M"),
                    end=(now + timedelta(minutes=12)).strftime("%Y-%m-%dT%H:%M"))
    programs = []
    recordings = []
    with ExitStack() as receivers:
        for channel, (color, count) in enumerate(zip(("red", "lime", "blue"), (20, 1, 1), strict=True)):
            event = requests.post(base + "/api/live-events", headers=auth, timeout=15, json=dict(
                title=f"Concurrent fixture {channel}", slug=f"concurrent-fixture-{channel}",
                visibility="public", type="live", latency="standard", save_replay=False, schedule=schedule))
            event.raise_for_status()
            item = event.json()
            production = f"{base}/api/live-events/{item['id']}/{item['occurrences'][0]['id']}"
            targets = production + "/destinations"
            for index in range(count):
                key = f"fixture-{channel}-{index}"
                destination = dict(name=f"Receiver {index}", server=f"rtmp://127.0.0.1:{free_port()}/live", key=key)
                port = int(destination["server"].split(":")[2].split("/")[0])
                path = Path(root) / f"{key}.flv"
                error_path = path.with_suffix(".log")
                error_log = receivers.enter_context(error_path.open("wb"))
                proc = receivers.enter_context(receive(ffmpeg, port, key, path, timeout=180, stderr=error_log))
                recordings.append((path, channel, proc, error_path))
                requests.post(targets, headers=auth, json=destination, timeout=10).raise_for_status()
            if count == 20:
                extra = requests.post(targets, headers=auth, timeout=10, json=dict(
                    name="Over limit", server="rtmp://127.0.0.1:1935/live", key="fixture-over-limit"))
                assert extra.status_code == 409
            encoder = requests.post(production + "/encoder", headers=auth, timeout=45)
            encoder.raise_for_status()
            programs.append((production, encoder.json(), color))

        def incomplete():
            return "\n".join(f"{path.name}: bytes={size(path)}, status={proc.poll()}, "
                             f"log={log.read_text(errors='replace')[-300:]}"
                             for path, _, proc, log in recordings if size(path) < 12000)

        with ExitStack() as encoders:
            active = [(production, encoders.enter_context(send_signal(
                ffmpeg, encoder["server"], encoder["key"], 92,
                video_source=f"color=c={color}:size=320x180:rate=24")))
                for production, encoder, color in programs]
            for production, encoder in active:
                wait_for_delivery(production, auth, "live", 42, encoder)
            wait_until(lambda: all(size(path) >= 12000 for path, *_ in recordings), 48, incomplete)
            assert all(encoder.poll() is None for _, encoder in active), "The three encoders did not overlap"

    for path, expected_channel, *_ in recordings:
        decode(ffmpeg, path)
        color = subprocess.run([str(ffmpeg), "-nostdin", "-v", "error", "-i", str(path),
                                "-vf", "scale=2:2,format=rgb24", "-frames:v", "1",
                                "-f", "rawvideo", "pipe:1"], capture_output=True, check=True, timeout=12).stdout[:3]
        assert len(color) == 3 and color[expected_channel] >= 150
        assert all(value < 75 for index, value in enumerate(color) if index != expected_channel), (
            f"Receiver {path.name} got the wrong program: {list(color)}")
    return dict(three_overlapping_real_inputs=True, receiver_counts=[20, 1, 1],
                decoded_audio_and_video_receivers=len(recordings),
                each_receiver_retained_its_own_program=True, rejected_twenty_first_destination=True)
