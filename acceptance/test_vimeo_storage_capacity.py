import errno
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import vimeo_transfer
from vimeo_transfer import InsufficientSpace, MediaFailure, store


class FakeResponse:
    def __init__(self, body, headers=None):
        self.body = body
        self.headers = headers or {}
        self._read = False
        self.closed = False

    def read(self, size=-1):
        if self._read:
            return b''
        self._read = True
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        self.closed = True


class FakeSource:
    def __init__(self, response):
        self.response = response
        self.opened = []

    def open(self, link, **kwargs):
        self.opened.append((link, kwargs))
        if callable(self.response):
            return self.response()
        return self.response


class FailingWrite:
    def __init__(self, handle):
        self.handle = handle

    def write(self, data):
        raise OSError(errno.ENOSPC, 'No space left on device')

    def tell(self):
        return self.handle.tell()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.handle.close()


def _set_free(monkeypatch, free):
    monkeypatch.setattr(
        vimeo_transfer.shutil,
        'disk_usage',
        lambda path: SimpleNamespace(free=free),
    )


def _objects(tmp_path):
    objects = tmp_path / 'objects'
    objects.mkdir()
    return objects


def test_expected_size_stops_before_temp_and_write(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 9)
    response = FakeResponse(b'0123456789', {'Content-Length': '10'})
    source = FakeSource(response)

    with pytest.raises(InsufficientSpace) as excinfo:
        store(tmp_path, source, 'http://example/media', 10, None)

    assert 'disk is full' in str(excinfo.value).lower()
    assert set(tmp_path.iterdir()) == {objects}
    assert list(objects.iterdir()) == []
    assert response.closed


def test_content_length_stops_before_temp_when_expected_unknown(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 2)
    response = FakeResponse(b'abc', {'Content-Length': '3'})
    source = FakeSource(response)

    with pytest.raises(InsufficientSpace):
        store(tmp_path, source, 'http://example/media', None, None)

    assert set(tmp_path.iterdir()) == {objects}
    assert list(objects.iterdir()) == []
    assert response.closed


def test_absent_content_length_uses_known_expected_capacity(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 100)
    body = b'known expected'
    response = FakeResponse(body, {})
    source = FakeSource(response)

    result = store(tmp_path, source, 'http://example/media', len(body), None)

    key = hashlib.sha256(body).hexdigest()
    assert result == {'sha256': key, 'bytes': len(body)}
    assert (objects / key).read_bytes() == body


def test_enospc_during_write_is_capacity_failure_and_removes_partial(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 100)
    source = FakeSource(FakeResponse(b'abc', {'Content-Length': '3'}))
    real_open = Path.open

    def failing_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        mode = args[0] if args else kwargs.get('mode', 'r')
        if self.parent == tmp_path and 'w' in mode:
            return FailingWrite(handle)
        return handle

    monkeypatch.setattr(Path, 'open', failing_open)

    with pytest.raises(InsufficientSpace) as excinfo:
        store(tmp_path, source, 'http://example/media', None, None)

    assert not isinstance(excinfo.value, MediaFailure)
    assert 'interrupted' not in str(excinfo.value).lower()
    assert set(tmp_path.iterdir()) == {objects}
    assert list(objects.iterdir()) == []


def test_enospc_without_announced_or_expected_size_is_capacity_failure(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 100)
    source = FakeSource(FakeResponse(b'abc', {}))
    real_open = Path.open

    def failing_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        mode = args[0] if args else kwargs.get('mode', 'r')
        if self.parent == tmp_path and 'w' in mode:
            return FailingWrite(handle)
        return handle

    monkeypatch.setattr(Path, 'open', failing_open)

    with pytest.raises(InsufficientSpace):
        store(tmp_path, source, 'http://example/media', None, None)

    assert set(tmp_path.iterdir()) == {objects}
    assert list(objects.iterdir()) == []


def test_enospc_during_replace_is_capacity_failure_and_removes_partial(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 100)
    source = FakeSource(FakeResponse(b'abc', {'Content-Length': '3'}))

    def failing_replace(self, target):
        raise OSError(errno.ENOSPC, 'No space left on device')

    monkeypatch.setattr(Path, 'replace', failing_replace)

    with pytest.raises(InsufficientSpace):
        store(tmp_path, source, 'http://example/media', None, None)

    assert set(tmp_path.iterdir()) == {objects}
    assert list(objects.iterdir()) == []


def test_corrupt_same_length_destination_object_is_repaired(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    _set_free(monkeypatch, 100)
    body = b'correct payload'
    corrupted = b'corrupt payload'
    assert len(body) == len(corrupted)
    key = hashlib.sha256(body).hexdigest()
    existing = objects / key
    existing.write_bytes(corrupted)
    source = FakeSource(FakeResponse(body, {'Content-Length': str(len(body))}))

    result = store(tmp_path, source, 'http://example/media', None, None)

    assert result == {'sha256': key, 'bytes': len(body)}
    assert existing.read_bytes() == body
    assert list(objects.iterdir()) == [existing]


def test_capacity_failure_then_successful_retry(tmp_path, monkeypatch):
    objects = _objects(tmp_path)
    state = {'free': 2}
    monkeypatch.setattr(
        vimeo_transfer.shutil,
        'disk_usage',
        lambda path: SimpleNamespace(free=state['free']),
    )
    body = b'abc'

    def response():
        return FakeResponse(body, {'Content-Length': '3'})

    source = FakeSource(response)

    with pytest.raises(InsufficientSpace):
        store(tmp_path, source, 'http://example/media', None, None)

    assert set(tmp_path.iterdir()) == {objects}
    assert list(objects.iterdir()) == []

    state['free'] = 100
    result = store(tmp_path, source, 'http://example/media', None, None)
    key = hashlib.sha256(body).hexdigest()

    assert result == {'sha256': key, 'bytes': 3}
    assert (objects / key).read_bytes() == body
