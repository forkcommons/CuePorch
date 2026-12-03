"""Keep portable subtitle translation history restorable, inert and free of local secrets."""
from contextlib import ExitStack, closing
import json
import secrets
import sqlite3

import pytest

from cueporch import checksum, dump
from desktop_service import main
from institution import create_app
from subtitle_translation_batches import restore_history


BATCH = "3f6d55d6-8a3c-4b17-9a56-1cbfe1d3e0b1"
WORKS = ["5d0f2f1e-6f7a-4c2b-9e4d-3a1b2c3d4e5f", "6e1a3b2c-7a8b-4d3c-8f5e-4b2c3d4e5f60",
         "7f2b4c3d-8b9c-4e4d-9a6f-5c3d4e5f6071", "8a3c5d4e-9cad-4f5e-8b70-6d4e5f607182"]
JOBS = {"complete": "caption-" + "a" * 32, "queued": "caption-" + "b" * 32, "running": "caption-" + "c" * 32}


def archive(path, document):
    path.mkdir()
    rights = path / "rights-and-routes.json"
    rights.write_text(json.dumps(document), encoding="utf8")
    (path / "SHA256.json").write_text(json.dumps({rights.name: checksum(rights)}), encoding="utf8")
    return path


@pytest.fixture
def launch(monkeypatch, tmp_path):
    monkeypatch.setattr("institution.library_worker.start", lambda *_: lambda: None)
    stacks = []

    def start(name, institution="station"):
        home = tmp_path / name
        (home / "collection" / "objects").mkdir(parents=True)
        dump(home / "collection" / "manifest.json", dict(schema=1, institution=institution, works=[]))
        key = secrets.token_urlsafe(32)
        stack = ExitStack()
        app = create_app(home / "collection", home / "institution.sqlite", key, institution)
        for extension, stop in app.extensions.items():
            if extension.startswith("stop_") and callable(stop):
                stack.callback(stop)
        stacks.append(stack)
        return home, app.test_client(), {"Authorization": "Bearer " + key}

    yield start
    for stack in reversed(stacks):
        stack.close()


def seed(database):
    """Two finished items, one running, one waiting for approval, all with local-only metadata."""
    with closing(sqlite3.connect(database)) as con, con:
        for state, job in JOBS.items():
            con.execute("""INSERT INTO caption_job(id,work,version,language,replaces,state,created,error)
                VALUES(?,?,?,?,?,?,?,?)""", (job, WORKS[0], "version-marker", "en", None, state, 1.0, None))
        con.execute("INSERT INTO action(id,step,payload,status,decision,actor,created) VALUES(?,?,?,?,?,?,?)",
                    (JOBS["queued"], "caption", "{}", "waiting", None, None, 2.0))
        con.execute("INSERT INTO subtitle_translation_batch VALUES(?,?,?,?,?,?)",
                    (BATCH, "en", "fr", None, 10.0, json.dumps(WORKS)))
        rows = (("Panel discussion", "complete", JOBS["complete"], None),
                ("Council session", "waiting", JOBS["queued"], None),
                ("Interview rushes", "running", JOBS["running"], None),
                ("Zoning hearing", "skipped", None, "This cut has no subtitle track in the source language."))
        for index, (title, _, job, reason) in enumerate(rows):
            con.execute("INSERT INTO subtitle_translation_item(batch,work,title,job,reason) VALUES(?,?,?,?,?)",
                        (BATCH, WORKS[index], title, job, reason))


def records(database):
    with closing(sqlite3.connect(database)) as con, con:
        return [json.loads(row[0]) for row in con.execute("SELECT record FROM subtitle_translation_archive")]


def test_portable_translation_history_round_trip_is_read_only(monkeypatch, tmp_path, launch, capsys):
    source, _, _ = launch("source")
    seed(source / "institution.sqlite")
    portable = tmp_path / "portable"
    monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(source), "--export-archive", str(portable)])
    main()

    rights = portable / "rights-and-routes.json"
    raw = rights.read_text(encoding="utf8")
    exported, = json.loads(raw)["subtitle_translation_batches"]
    assert exported == dict(id=BATCH, source="en", target="fr", folder=None, created=10.0, items=[
        dict(work=WORKS[1], title="Council session", state="waiting", job=JOBS["queued"], reason=None),
        dict(work=WORKS[2], title="Interview rushes", state="running", job=JOBS["running"], reason=None),
        dict(work=WORKS[0], title="Panel discussion", state="complete", job=JOBS["complete"], reason=None),
        dict(work=WORKS[3], title="Zoning hearing", state="skipped", job=None,
             reason="This cut has no subtitle track in the source language."),
    ])
    for item in exported["items"]:
        assert set(item) == {"work", "title", "state", "job", "reason"}
    assert "version-marker" not in raw and json.dumps(WORKS) not in raw

    destination, client, auth = launch("destination")
    database = destination / "institution.sqlite"
    monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(destination),
                                     "--restore-translation-history", str(portable)])
    main()
    assert json.loads(capsys.readouterr().out) == {"restored_batches": 1}
    main()
    assert json.loads(capsys.readouterr().out) == {"restored_batches": 0}
    assert records(database) == [exported]

    with closing(sqlite3.connect(database)) as con:
        for table in ("subtitle_translation_batch", "subtitle_translation_item", "caption_job", "action"):
            assert con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    route = "/api/library/subtitle-translations/" + BATCH
    assert client.get(route).status_code == 403
    assert client.get(route, headers=auth).json == exported | {"restored": True}
    assert client.put(route, headers=auth).status_code == 409
    summary = client.get("/api/library/subtitle-translations", headers=auth).json["batches"]
    assert [(row["id"], row["items"], row["restored"]) for row in summary] == [(BATCH, 4, True)]
    assert client.post("/api/library/subtitle-translations", headers=auth, json=dict(
        id=BATCH, source_language="en", target_language="fr", works=[WORKS[0]])).status_code == 409

    repeated = tmp_path / "repeated"
    monkeypatch.setattr("sys.argv", ["cueporch-service", "--data", str(destination),
                                     "--export-archive", str(repeated)])
    main()
    assert json.loads((repeated / "rights-and-routes.json").read_text(encoding="utf8"))[
        "subtitle_translation_batches"] == [exported]


def test_archive_without_translation_history_restores_nothing(tmp_path, launch):
    destination, _, _ = launch("legacy-destination")
    database = destination / "institution.sqlite"
    legacy = archive(tmp_path / "legacy", dict(schema=1, institution="station"))
    assert restore_history(legacy, database) == {"restored_batches": 0}
    assert records(database) == []
    rights = legacy / "rights-and-routes.json"
    rights.write_text(rights.read_text(encoding="utf8") + " ", encoding="utf8")
    with pytest.raises(ValueError, match="checksum"):
        restore_history(legacy, database)
    foreign = archive(tmp_path / "foreign", dict(schema=1, institution="elsewhere"))
    with pytest.raises(ValueError, match="institutions do not match"):
        restore_history(foreign, database)
    malformed = archive(tmp_path / "malformed", dict(
        schema=1, institution="station", subtitle_translation_batches=dict()))
    with pytest.raises(ValueError, match="usable portable subtitle translation history"):
        restore_history(malformed, database)
    stale = archive(tmp_path / "stale", dict(
        schema=2, institution="station", subtitle_translation_batches=[]))
    with pytest.raises(ValueError, match="usable portable subtitle translation history"):
        restore_history(stale, database)
    empty = archive(tmp_path / "empty", dict(
        schema=1, institution="station", subtitle_translation_batches=[]))
    assert restore_history(empty, database) == {"restored_batches": 0}
    assert records(database) == []
