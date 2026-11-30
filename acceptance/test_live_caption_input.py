import io
import json
import runpy
import sys
import types
from contextlib import redirect_stdout
from pathlib import Path


FULL_BLOCK = b'a' * 32000
TAIL = b'tail'


class FakeStreamingError(Exception):
    pass


class FakeEvent:
    def __init__(self, seq, **payload):
        self.seq = seq
        self._payload = payload

    def to_dict(self):
        return {'seq': self.seq, **self._payload}


class FakeSession:
    instances = []

    def __init__(self, language=None):
        self.language = language
        self.finished = False
        self.cancelled = False
        self.fed_chunks = []
        self.finish_calls = 0
        self.duration_s = 0.0
        self._pending = bytearray()
        self._control_tick = False
        type(self).instances.append(self)

    @property
    def queued_audio_bytes(self):
        return len(self._pending)

    def start(self):
        pass

    def feed(self, block):
        block = bytes(block)
        assert self.queued_audio_bytes == 0, 'overlap: previous audio not acknowledged'
        self.fed_chunks.append(block)
        self._pending.extend(block)
        self._control_tick = True

    def read_event(self, timeout=None):
        if not self._pending:
            return None
        if self._control_tick:
            self._control_tick = False
            return None
        self._pending.clear()
        return None

    def finish(self, timeout=None):
        self.finish_calls += 1
        tail = bytes(self._pending)
        self._pending.clear()
        self.finished = True
        self.duration_s = 2.0
        return FakeEvent(1, tail=tail.decode('ascii'))

    def events_since(self, seq):
        return []

    def cancel(self):
        self.cancelled = True


def test_transcribe_batches_acknowledges_and_feeds_tail(monkeypatch):
    FakeSession.instances = []
    data = FULL_BLOCK * 2 + TAIL
    stdin = types.SimpleNamespace(buffer=io.BytesIO(data))
    monkeypatch.setattr(sys, 'stdin', stdin)

    textflowkit = types.ModuleType('textflowkit')
    core = types.ModuleType('textflowkit.core')
    streaming = types.ModuleType('textflowkit.core.streaming')
    streaming.StreamingError = FakeStreamingError
    streaming.StreamingSession = FakeSession
    textflowkit.core = core
    core.streaming = streaming
    monkeypatch.setitem(sys.modules, 'textflowkit', textflowkit)
    monkeypatch.setitem(sys.modules, 'textflowkit.core', core)
    monkeypatch.setitem(sys.modules, 'textflowkit.core.streaming', streaming)

    worker = Path(__file__).resolve().parent.parent / 'live_caption_worker.py'
    namespace = runpy.run_path(str(worker), run_name='live_caption_worker_under_test')
    transcribe = namespace['transcribe']

    out = io.StringIO()
    with redirect_stdout(out):
        result = transcribe('en')

    assert result == 0
    session = FakeSession.instances[-1]
    assert session.language == 'en'
    assert session.fed_chunks == [FULL_BLOCK, FULL_BLOCK, TAIL]
    assert b''.join(session.fed_chunks) == data
    assert session.finish_calls == 1
    assert session.finished is True
    assert session.cancelled is False

    messages = [json.loads(line) for line in out.getvalue().splitlines()]
    assert messages[0] == {'type': 'ready', 'sample_rate': 16000}
    assert sum(m['type'] == 'finished' for m in messages) == 1
    assert not any(m['type'] == 'error' for m in messages)
    finished = next(m for m in messages if m['type'] == 'finished')
    assert finished['event']['tail'] == TAIL.decode('ascii')
