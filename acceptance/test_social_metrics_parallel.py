"""Concurrency regression tests for the parallel social metrics lookup pool."""

import threading
import time

import pytest
from werkzeug.exceptions import abort

import social_metrics as sm


def make_items(count):
    return [({"n": i}, {"provider": "fake", "remote": f"r{i}"}, object(), "rev", "dest") for i in range(count)]


def reported(i):
    return "reported", {**sm.empty_metrics(), "views": i}, None


def test_results_follow_input_order_when_later_items_finish_first(monkeypatch):
    count = 8
    finished = []

    def fake_measure(job, _connection, _revision, _destination):
        i = int(job["remote"][1:])
        time.sleep((count - i) * 0.02)  # item 0 is slowest, last item fastest
        finished.append(i)
        return reported(i)
    monkeypatch.setattr(sm, "measure", fake_measure)
    results = sm.measure_all(make_items(count))
    assert results == [reported(i) for i in range(count)]
    assert finished != sorted(finished)  # completion order really differed


def test_lookups_run_concurrently_and_are_bounded(monkeypatch):
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}
    barrier = threading.Barrier(8, timeout=10)

    def fake_measure(job, *_args):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        try:
            if int(job["remote"][1:]) < 8:
                barrier.wait()  # only passes if 8 lookups are in flight together
            else:
                time.sleep(0.01)
            return reported(int(job["remote"][1:]))
        finally:
            with lock:
                state["now"] -= 1
    monkeypatch.setattr(sm, "measure", fake_measure)
    assert sm.measure_all(make_items(40)) == [reported(i) for i in range(40)]
    assert state["peak"] == sm.MAX_WORKERS == 8


def test_explicit_worker_cap_is_respected(monkeypatch):
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def fake_measure(job, *_args):
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.02)
        with lock:
            state["now"] -= 1
        return reported(int(job["remote"][1:]))
    monkeypatch.setattr(sm, "measure", fake_measure)
    assert len(sm.measure_all(make_items(12), max_workers=3)) == 12
    assert 1 < state["peak"] <= 3


def test_zero_or_one_item_skips_the_pool(monkeypatch):
    threads = []

    def fake_measure(job, *_args):
        threads.append(threading.get_ident())
        return reported(1)
    monkeypatch.setattr(sm, "measure", fake_measure)
    assert sm.measure_all([]) == []
    assert sm.measure_all(make_items(1)) == [reported(1)]
    assert threads == [threading.get_ident()]


def test_http_and_provider_errors_are_isolated_per_item(monkeypatch):
    def reader(_connection, _revision, remote, _destination):
        if remote == "r1":
            abort(403)
        if remote == "r2":
            raise sm.Unavailable("no data here")
        if remote == "r3":
            abort(429)
        if remote == "r4":
            time.sleep(0.1)  # slow sibling still completes
            abort(502)  # what a provider timeout is mapped to
        if remote == "r5":
            return {}
        return {"views": int(remote[1:])}
    monkeypatch.setitem(sm.READERS, "fake", reader)
    results = sm.measure_all(make_items(8))
    assert [r[0] for r in results] == [
        "reported", "permission", "unavailable", "rate_limit", "unavailable", "unavailable", "reported", "reported"]
    assert results[0][1]["views"] == 0 and results[6][1]["views"] == 6 and results[7][1]["views"] == 7
    assert results[2][2] == "no data here"
    for item, expected in zip(make_items(8), results):  # same shape as sequential measure()
        assert sm.measure(item[1], item[2], item[3], item[4]) == expected


def test_unexpected_error_lets_siblings_finish_then_surfaces_first_in_order(monkeypatch):
    done = []

    def reader(_connection, _revision, remote, _destination):
        if remote in ("r2", "r5"):
            raise RuntimeError(remote)
        time.sleep(0.05)
        done.append(remote)
        return {"views": 1}
    monkeypatch.setitem(sm.READERS, "fake", reader)
    with pytest.raises(RuntimeError, match="r2"):
        sm.measure_all(make_items(8))
    assert sorted(done) == ["r0", "r1", "r3", "r4", "r6", "r7"]


def test_no_cross_item_state_corruption(monkeypatch):
    items = make_items(60)
    snapshot = [(dict(e), dict(j)) for e, j, *_ in items]

    def reader(_connection, _revision, remote, destination):
        time.sleep(0.001 * (hash(remote) % 5))
        n = int(remote[1:])
        return {"views": n, "likes": n * 2, "comments": n * 3, "extra": "ignored"}
    monkeypatch.setitem(sm.READERS, "fake", reader)
    results = sm.measure_all(items)
    for n, (status, values, reason) in enumerate(results):
        assert (status, reason) == ("reported", None)
        assert values == {"views": n, "impressions": None, "likes": n * 2, "comments": n * 3, "shares": None}
    assert len({id(r[1]) for r in results}) == 60  # no shared metrics dict
    assert [(dict(e), dict(j)) for e, j, *_ in items] == snapshot  # inputs untouched
