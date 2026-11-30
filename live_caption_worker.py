"""Read the CuePorch program's PCM and reuse TextFlowKit's streaming core."""

import json
import sys

from textflowkit.core.streaming import StreamingError, StreamingSession


PCM_FRAME_BYTES = 32000  # One second of 16 kHz, 16-bit mono.


def send(kind, **values):
    print(json.dumps(dict(type=kind, **values), separators=(",", ":")), flush=True)


def transcribe(language):
    live = StreamingSession(language=language)
    last = 0

    def emit(event):
        nonlocal last
        if event is not None and event.seq > last:
            last = event.seq
            send("cue", event=event.to_dict())

    try:
        live.start()
        send("ready", sample_rate=16000)
        while True:
            block = sys.stdin.buffer.read(PCM_FRAME_BYTES)
            if not block:
                break
            live.feed(block)
            if len(block) < PCM_FRAME_BYTES:
                break
            while True:
                event = live.read_event(timeout=0.2)
                emit(event)
                if event is None and live.queued_audio_bytes == 0:
                    break
        terminal = live.finish(timeout=15)
        for event in live.events_since(last + 1):
            emit(event)
        send("finished", event=terminal.to_dict(), duration=live.duration_s)
        return 0
    except StreamingError as error:
        send("error", code=error.code)
        return 1
    finally:
        if not live.finished:
            live.cancel()


if __name__ == "__main__":
    sys.exit(transcribe(sys.argv[1] if len(sys.argv) == 2 else None))
