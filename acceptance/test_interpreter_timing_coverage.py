from datetime import datetime, timezone
from types import SimpleNamespace

from event_audio import Fragment
import event_interpreter_timing as timing


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def fragment(name, start, duration):
    return Fragment(name, float(start), float(duration), None)


def manifest(fragments):
    lines = [
        '#EXTM3U',
        '#EXT-X-VERSION:3',
        '#EXT-X-TARGETDURATION:2',
        '#EXT-X-MEDIA-SEQUENCE:0',
    ]
    for item in fragments:
        date = datetime.fromtimestamp(item.start, timezone.utc).isoformat()
        lines.append(f'#EXT-X-PROGRAM-DATE-TIME:{date}')
        lines.append(f'#EXTINF:{item.duration:.6f},')
        lines.append(item.name)
    return '\n'.join(lines) + '\n'


def install(monkeypatch, tmp_path, programme, interpreter, clock):
    primary_text = manifest(programme)
    primary_dir = tmp_path / 'primary'
    primary_dir.mkdir()
    interpreter_dir = tmp_path / 'interpreter'
    interpreter_dir.mkdir()
    primary = SimpleNamespace(path=primary_dir)
    item = SimpleNamespace(
        path=interpreter_dir,
        live=lambda: True,
        language='en',
        name='Interpreter',
        directory=tmp_path,
    )

    def read_timeline(directory, rendition, allow_discontinuity=False):
        if rendition == 0:
            return primary_text, programme
        return '', interpreter['fragments']

    monkeypatch.setattr(timing, 'read_timeline', read_timeline)
    monkeypatch.setattr(timing, 'decode_pcm', lambda path: b'\0\0' * 100)
    monkeypatch.setattr(timing, 'monotonic', clock, raising=False)

    renders = []

    def render(self, target, sources, item):
        (self.path / ('1-' + target.name[2:])).write_bytes(b'audio')
        renders.append((target.name, [source.name for source in sources]))

    monkeypatch.setattr(timing.AlignedAudio, 'render', render)
    aligned = timing.AlignedAudio(primary)
    aligned.path = tmp_path / 'aligned'
    aligned.path.mkdir()
    return aligned, item, renders


def test_delayed_suffix_and_zero_overlap_then_complete_intervals(monkeypatch, tmp_path):
    programme = [fragment(f'0-{index}.ts', index * 2.0, 2.0) for index in range(5)]
    clock = Clock()
    interpreter = {'fragments': [fragment('1-0.ts', 0.0, 2.0)]}
    aligned, item, renders = install(monkeypatch, tmp_path, programme, interpreter, clock)

    aligned.update(item)
    assert renders == [('0-0.ts', ['1-0.ts'])]
    assert aligned.latest == 0

    clock.now = 0.5
    aligned.update(item)
    assert renders == [('0-0.ts', ['1-0.ts'])]

    clock.now = 0.8
    interpreter['fragments'] = [fragment('1-0.ts', 0.0, 4.1)]
    aligned.update(item)
    assert renders == [
        ('0-0.ts', ['1-0.ts']),
        ('0-1.ts', ['1-0.ts']),
    ]
    assert aligned.latest == 1

    clock.now = 1.6
    interpreter['fragments'] = [fragment('1-0.ts', 0.0, 6.1)]
    aligned.update(item)
    assert renders[-1] == ('0-2.ts', ['1-0.ts'])

    clock.now = 2.4
    interpreter['fragments'] = [fragment('1-0.ts', 0.0, 8.1)]
    aligned.update(item)
    assert renders[-1] == ('0-3.ts', ['1-0.ts'])
    assert [name for name, _ in renders] == ['0-0.ts', '0-1.ts', '0-2.ts', '0-3.ts']
    assert (aligned.path / '1.m3u8').is_file()
    audio = (aligned.path / '1.m3u8').read_text()
    assert '1-0.ts' in audio
    assert '1-3.ts' in audio
    assert 'Interpreter' in (aligned.path / 'master.m3u8').read_text()


def test_permanent_stall_falls_back_at_deadline_without_new_waits(monkeypatch, tmp_path):
    programme = [fragment(f'0-{index}.ts', index * 2.0, 2.0) for index in range(4)]
    clock = Clock()
    interpreter = {'fragments': [fragment('1-0.ts', 0.0, 1.0)]}
    aligned, item, renders = install(monkeypatch, tmp_path, programme, interpreter, clock)

    aligned.update(item)
    assert renders == []

    clock.now = 0.5
    aligned.update(item)
    assert renders == []

    clock.now = 1.1
    aligned.update(item)
    assert renders == [
        ('0-0.ts', ['1-0.ts']),
        ('0-1.ts', []),
        ('0-2.ts', []),
    ]
    assert aligned.latest == 2


def test_inactive_interpreter_original_continues(monkeypatch, tmp_path):
    programme = [fragment(f'0-{index}.ts', index * 2.0, 2.0) for index in range(4)]
    clock = Clock()
    interpreter = {'fragments': [fragment('1-0.ts', 0.0, 2.0)]}
    aligned, item, renders = install(monkeypatch, tmp_path, programme, interpreter, clock)

    aligned.update(item)
    assert renders == [('0-0.ts', ['1-0.ts'])]

    item.path = None
    clock.now = 0.2
    aligned.update(item)
    assert ('0-1.ts', []) in renders
    assert renders[-1] == ('0-2.ts', [])


def test_target_starting_before_interpreter_begins(monkeypatch, tmp_path):
    programme = [fragment(f'0-{index}.ts', index * 2.0, 2.0) for index in range(4)]
    clock = Clock()
    interpreter = {'fragments': [fragment('1-0.ts', 1.0, 0.5)]}
    aligned, item, renders = install(monkeypatch, tmp_path, programme, interpreter, clock)

    aligned.update(item)
    assert renders == []

    clock.now = 0.5
    interpreter['fragments'] = [fragment('1-0.ts', 1.0, 1.1)]
    aligned.update(item)
    assert renders == [('0-0.ts', ['1-0.ts'])]
    assert aligned.latest == 0


def test_before_first_interpretation_keeps_original_archive_unchanged(monkeypatch, tmp_path):
    programme = [fragment(f'0-{index}.ts', index * 2.0, 2.0) for index in range(4)]
    clock = Clock()
    interpreter = {'fragments': [fragment('1-0.ts', -2.0, 1.0)]}
    aligned, item, renders = install(monkeypatch, tmp_path, programme, interpreter, clock)

    aligned.update(item)
    assert renders == []

    clock.now = 2.0
    aligned.update(item)
    assert renders == []
    assert list(aligned.path.glob('1-*.ts')) == []
    assert not (aligned.path / 'master.m3u8').exists()


def test_continuously_advancing_interpreter_uses_per_target_deadline(monkeypatch, tmp_path):
    programme = [fragment(f'0-{index}.ts', index * 2.0, 2.0) for index in range(5)]
    clock = Clock()
    interpreter = {'fragments': [fragment('1-0.ts', 0.0, 0.5)]}
    aligned, item, renders = install(monkeypatch, tmp_path, programme, interpreter, clock)

    aligned.update(item)
    assert renders == []

    clock.now = 0.4
    interpreter['fragments'] = [
        fragment('1-0.ts', 0.0, 0.5),
        fragment('1-1.ts', 0.5, 0.5),
    ]
    aligned.update(item)
    assert renders == []

    clock.now = 1.1
    aligned.update(item)
    assert renders == [('0-0.ts', ['1-0.ts', '1-1.ts'])]
    assert aligned.latest == 0