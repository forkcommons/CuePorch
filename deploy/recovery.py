"""Consistent snapshot backup and verified restore for CuePorch deployments (Compose or standalone)."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from filelock import FileLock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cueporch import checksum, dump, verify
from live_slide_recovery import copy_decks, has_table
from protected_dash_recovery import FOLDER as PROTECTED_DASH, copy_generations


SHA256SUMS_NAME = "SHA256SUMS.txt"
HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def compose(host, *args, **kwargs):
    return subprocess.run(["docker", "compose", *args], cwd=host, check=True, **kwargs)


def _check_sqlite_integrity(db_path):
    """Run PRAGMA integrity_check on a SQLite database in read-only mode."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        rows = [row[0] for row in con.execute("PRAGMA integrity_check").fetchall()]
    if rows != ["ok"]:
        raise ValueError(f"SQLite integrity check failed: {'; '.join(map(str, rows[:5]))}")
    return rows


def _is_wal_mode(db_path):
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
            row = con.execute("PRAGMA journal_mode").fetchone()
            return bool(row and str(row[0]).lower() == "wal")
    except sqlite3.Error:
        return False


def _copy_collection_consistent(collection, destination):
    """Copy collection files while ignoring lock files and transient upload scratch directories."""
    collection = Path(collection).resolve()
    objects_dir = collection / "objects"
    destination.mkdir(parents=True, exist_ok=True)

    # Copy manifest.json first so any concurrently replaced manifest is read cleanly.
    manifest_src = collection / "manifest.json"
    if manifest_src.is_file():
        shutil.copy2(manifest_src, destination / "manifest.json")

    for dirpath, dirnames, filenames in os.walk(collection):
        current = Path(dirpath)
        rel = current.relative_to(collection)
        if current == collection:
            dirnames[:] = [
                d for d in dirnames
                if d != PROTECTED_DASH and not d.startswith(".render-")
            ]
        elif current == objects_dir:
            # Content-addressed objects live directly inside objects/; subdirectories
            # are transient upload/transcode temp dirs that may disappear mid-backup.
            dirnames[:] = []
        else:
            dirnames[:] = [d for d in dirnames if not d.startswith(".render-")]

        target_dir = destination / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in filenames:
            if name.endswith(".lock") or name.startswith(".render-") or name.startswith(".poster-"):
                continue
            if current == collection and name == "manifest.json":
                continue
            src_file = current / name
            dst_file = target_dir / name
            try:
                shutil.copy2(src_file, dst_file)
            except FileNotFoundError:
                # Only tolerate unreferenced transient files disappearing during live backup;
                # verify() below guarantees every referenced object is present and intact.
                if current == objects_dir and not HEX_DIGEST_RE.fullmatch(name):
                    continue
                raise


def _verify_posters(collection, db_path=None):
    """Verify poster objects referenced by manifest.json and library_thumbnail exist."""
    objects = collection / "objects"
    manifest = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))
    digests = set()
    for work in manifest.get("works") or []:
        poster = work.get("poster")
        if isinstance(poster, str) and HEX_DIGEST_RE.fullmatch(poster):
            digests.add(poster)
    if db_path and Path(db_path).is_file():
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as con:
            if has_table(con, "library_thumbnail"):
                for (digest,) in con.execute("SELECT object FROM library_thumbnail WHERE object IS NOT NULL"):
                    if isinstance(digest, str) and HEX_DIGEST_RE.fullmatch(digest):
                        digests.add(digest)
    for digest in sorted(digests):
        path = objects / digest
        if not path.is_file() or checksum(path) != digest:
            raise ValueError(f"Poster object verification failed for {digest}")


def _write_integrity_manifests(output):
    """Write SHA256SUMS.txt (standard sha256sum format) and snapshot.json."""
    files = sorted(
        (f for f in output.rglob("*") if f.is_file()),
        key=lambda p: p.relative_to(output).as_posix(),
    )
    payload_hashes = {
        f.relative_to(output).as_posix(): checksum(f)
        for f in files
    }
    sums_path = output / SHA256SUMS_NAME
    sums_path.write_text(
        "".join(f"{digest}  {rel}\n" for rel, digest in payload_hashes.items()),
        encoding="utf-8",
    )
    snapshot_hashes = dict(payload_hashes)
    snapshot_hashes[SHA256SUMS_NAME] = checksum(sums_path)
    dump(output / "snapshot.json", snapshot_hashes)
    return snapshot_hashes


def _parse_sha256sums(path):
    entries = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        if "  " not in line:
            raise ValueError(f"Malformed {SHA256SUMS_NAME} entry: {line!r}")
        digest, rel = line.split("  ", 1)
        if not HEX_DIGEST_RE.fullmatch(digest):
            raise ValueError(f"Invalid SHA-256 digest in {SHA256SUMS_NAME}")
        entries[rel] = digest
    return entries


def _verify_manifest_entries(snapshot, entries):
    root = snapshot.resolve()
    for key, digest in entries.items():
        if not key or key.startswith("/") or "\\" in key:
            raise ValueError("Backup verification failed")
        item = (snapshot / key).resolve()
        if not item.is_relative_to(root) or not item.is_file() or checksum(item) != digest:
            raise ValueError("Backup verification failed")


def _reject_symlinks(snapshot):
    if snapshot.is_symlink():
        raise ValueError("Backup archive must not be a symlink")
    for dirpath, dirnames, filenames in os.walk(snapshot, followlinks=False):
        current = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = current / name
            if entry.is_symlink():
                raise ValueError(f"Backup archive contains a symlink: {entry.relative_to(snapshot)}")


def _chmod_secret(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _verify_snapshot(snapshot):
    """Verify SHA256SUMS.txt, snapshot.json, and SQLite integrity before restoring."""
    _reject_symlinks(snapshot)
    sums_path = snapshot / SHA256SUMS_NAME
    json_path = snapshot / "snapshot.json"
    if not sums_path.is_file() and not json_path.is_file():
        raise ValueError("Backup archive is missing SHA256SUMS.txt and snapshot.json")
    hashes = {}
    if sums_path.is_file():
        sums = _parse_sha256sums(sums_path)
        _verify_manifest_entries(snapshot, sums)
        hashes.update(sums)
    if json_path.is_file():
        json_hashes = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(json_hashes, dict):
            raise ValueError("Backup archive snapshot.json must be a JSON object")
        _verify_manifest_entries(snapshot, json_hashes)
        hashes.update(json_hashes)
    db_file = snapshot / "institution.sqlite"
    if db_file.is_file():
        _check_sqlite_integrity(db_file)
    return hashes


def _prune_snapshots(parent, keep, current):
    if keep < 1:
        raise ValueError("--keep must be at least 1")
    current_resolved = current.resolve()
    candidates = []
    for entry in parent.iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        if entry.resolve() == current_resolved:
            continue
        if (entry / SHA256SUMS_NAME).is_file() or (entry / "snapshot.json").is_file():
            candidates.append((entry.stat().st_mtime, entry.name, entry))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, old in candidates[keep - 1:]:
        shutil.rmtree(old)


def _snapshot_database(db, collection, output):
    """Take a consistent SQLite online backup and copy referenced decks/generations."""
    db_resolved = Path(db).resolve()
    target_db = output / "institution.sqlite"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target_db), flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except FileExistsError:
        _chmod_secret(target_db)
    with (
        closing(sqlite3.connect(db_resolved.as_uri() + "?mode=ro", uri=True, timeout=30)) as source,
        closing(sqlite3.connect(target_db)) as target,
    ):
        source.backup(target)
        # Switch snapshot DB out of WAL before mutating/verifying so no -wal/-shm
        # sidecars are created or hashed into SHA256SUMS.txt / snapshot.json.
        target.execute("PRAGMA journal_mode=DELETE")
        copy_decks(target, db_resolved.parent, output)
        copy_generations(target, collection, output / "collection")
        if has_table(target, "live_slide_program"):
            with target:
                target.execute("DELETE FROM live_slide_program")
        target.commit()
        rows = [row[0] for row in target.execute("PRAGMA integrity_check").fetchall()]
        if rows != ["ok"]:
            raise ValueError(f"Backed-up SQLite integrity check failed: {'; '.join(map(str, rows[:5]))}")
    _chmod_secret(target_db)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{target_db}{suffix}")
        if sidecar.exists():
            _chmod_secret(sidecar)
    return target_db


def _copy_operator_state(db, output):
    db_resolved = Path(db).resolve()
    keyfile = db_resolved.parent / "operator.json"
    if keyfile.exists():
        shutil.copy2(keyfile, output / "operator.json")
        os.chmod(output / "operator.json", 0o600)
    receipts = db_resolved.parent / (db_resolved.stem + "-receipts")
    if receipts.exists():
        shutil.copytree(
            receipts,
            output / "institution-receipts",
            ignore=shutil.ignore_patterns("*.lock"),
        )


def _dump_postgres_container(container, output):
    if not isinstance(container, str) or not CONTAINER_NAME_RE.fullmatch(container):
        raise ValueError(f"Invalid PostgreSQL container name: {container!r}")
    with (output / "database.pgdump").open("wb") as stream:
        subprocess.run(
            ["docker", "exec", container, "pg_dump", "-U", "peertube", "-Fc", "peertube"],
            check=True,
            stdout=stream,
        )


def backup(host, collection, db, destination, *, keep=None, postgres_container=None,
           standalone=False, lock_timeout=60):
    host = Path(host)
    collection = Path(collection)
    destination = Path(destination)
    if keep is not None and keep < 1:
        raise ValueError("--keep must be at least 1")
    if destination.exists():
        raise ValueError("Choose an unused backup path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        output = Path(temp) / "snapshot"
        output.mkdir(mode=0o700)
        peertube_stopped = False
        if not standalone:
            active = compose(
                host,
                "ps",
                "--services",
                "--status",
                "running",
                capture_output=True,
                text=True,
            ).stdout.splitlines()
            if "postgres" not in active or "peertube" not in active:
                raise ValueError("Start the source instance before taking its snapshot")
            compose(host, "stop", "peertube")
            peertube_stopped = True
        try:
            if not standalone:
                with (output / "database.pgdump").open("wb") as stream:
                    compose(
                        host,
                        "exec",
                        "-T",
                        "postgres",
                        "pg_dump",
                        "-U",
                        "peertube",
                        "-Fc",
                        "peertube",
                        stdout=stream,
                    )
                for volume in ("data", "config"):
                    with (output / (volume + ".tar")).open("wb") as stream:
                        compose(
                            host,
                            "run",
                            "--rm",
                            "--no-deps",
                            "-T",
                            "--entrypoint",
                            "tar",
                            "peertube",
                            "-C",
                            "/" + volume,
                            "-cf",
                            "-",
                            ".",
                            stdout=stream,
                        )
            elif postgres_container:
                _dump_postgres_container(postgres_container, output)

            # Coordinate with live uploads via .catalog.lock. In WAL mode (CuePorch default),
            # sqlite3.backup() snapshots committed state without blocking on an in-flight writer,
            # guaranteeing manifest.json, objects/, and institution.sqlite match cleanly.
            catalog_lock = FileLock(str(collection / ".catalog.lock"), timeout=lock_timeout)
            wal_db = bool(db) and Path(db).is_file() and _is_wal_mode(Path(db))
            target_db = None
            if db and not wal_db:
                # Non-WAL rollback-journal fallback: snapshot DB before taking .catalog.lock
                # to avoid lock-order inversion with writers that hold tx() then .catalog.lock.
                with catalog_lock:
                    _copy_collection_consistent(collection, output / "collection")
                target_db = _snapshot_database(db, collection, output)
            else:
                with catalog_lock:
                    if db:
                        target_db = _snapshot_database(db, collection, output)
                    _copy_collection_consistent(collection, output / "collection")

            # Verify the captured collection and posters before committing the backup.
            verify(output / "collection")
            _verify_posters(output / "collection", target_db)

            env_file = host / ".env"
            if env_file.is_file():
                shutil.copyfile(env_file, output / ".env")
                os.chmod(output / ".env", 0o600)
            compose_file = host / "compose.yml"
            if compose_file.is_file():
                shutil.copyfile(compose_file, output / "compose.yml")

            if db:
                _copy_operator_state(db, output)

            _write_integrity_manifests(output)
            output.rename(destination)
        finally:
            if peertube_stopped:
                compose(host, "start", "peertube")

    if keep is not None:
        _prune_snapshots(destination.parent, keep, destination)


def _restore_collection_and_db(snapshot, target, hashes):
    shutil.copytree(
        snapshot / "collection",
        target / "collection",
        ignore=shutil.ignore_patterns(PROTECTED_DASH),
    )
    verify(target / "collection")
    if (snapshot / "institution.sqlite").exists():
        shutil.copy2(snapshot / "institution.sqlite", target / "institution.sqlite")
        _check_sqlite_integrity(target / "institution.sqlite")
        with closing(
            sqlite3.connect((target / "institution.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
        ) as database:
            copy_decks(database, snapshot, target, verified=hashes)
            assets = {key.removeprefix("collection/") for key in hashes if key.startswith("collection/")}
            copy_generations(database, snapshot / "collection", target / "collection", verified=assets)
        _verify_posters(target / "collection", target / "institution.sqlite")
    else:
        _verify_posters(target / "collection")
    if (snapshot / "operator.json").exists():
        shutil.copy2(snapshot / "operator.json", target / "operator.json")
        os.chmod(target / "operator.json", 0o600)
    if (snapshot / "institution-receipts").exists():
        shutil.copytree(snapshot / "institution-receipts", target / "institution-receipts")


def restore(snapshot, host, port, rtmp, *, standalone=False):
    snapshot = Path(snapshot)
    host = Path(host)
    hashes = _verify_snapshot(snapshot)
    if host.exists():
        raise ValueError("Restore into an unused project directory")

    if standalone:
        host.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=host.parent) as temp:
            staged = Path(temp) / "restored"
            staged.mkdir(mode=0o700)
            for name in (".env", "compose.yml"):
                if (snapshot / name).is_file():
                    shutil.copy2(snapshot / name, staged / name)
                    if name == ".env":
                        _chmod_secret(staged / name)
            _restore_collection_and_db(snapshot, staged, hashes)
            staged.rename(host)
        return

    # Explicit unique Compose identity prevents attaching to a different deployment's volumes.
    project = (
        "cueporch-" + hashlib.sha256(str(host.resolve()).encode()).hexdigest()[:16]
    )
    prior = subprocess.check_output(
        [
            "docker",
            "volume",
            "ls",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + project,
        ],
        text=True,
    )
    if prior.strip():
        raise ValueError("Restore project already has volumes")
    host.mkdir(mode=0o700, parents=True)
    for name in (".env", "compose.yml"):
        shutil.copy2(snapshot / name, host / name)
        if name == ".env":
            _chmod_secret(host / name)
    entries = dict(
        line.split("=", 1)
        for line in (host / ".env").read_text().splitlines()
        if "=" in line
    )
    entries.update(
        COMPOSE_PROJECT_NAME=project, HTTP_PORT=str(port), RTMP_PORT=str(rtmp)
    )
    env_path = host / ".env"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(env_path), flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        if hasattr(os, "fchmod"):
            os.fchmod(handle.fileno(), 0o600)
        handle.write("".join(f"{k}={v}\n" for k, v in entries.items()))
    _chmod_secret(env_path)
    _restore_collection_and_db(snapshot, host, hashes)
    compose(host, "up", "-d", "--wait", "postgres", "redis")
    for _ in range(180):
        result = subprocess.run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "postgres",
                "pg_isready",
                "-q",
                "-h",
                "127.0.0.1",
                "-d",
                "peertube",
                "-U",
                "peertube",
            ],
            cwd=host,
        )
        if result.returncode == 0:
            break
        time.sleep(2)
    else:
        raise RuntimeError("Destination PostgreSQL never accepted TCP connections")
    with (snapshot / "database.pgdump").open("rb") as stream:
        compose(
            host,
            "exec",
            "-T",
            "postgres",
            "pg_restore",
            "-U",
            "peertube",
            "--exit-on-error",
            "-d",
            "peertube",
            stdin=stream,
        )
    for volume in ("data", "config"):
        with (snapshot / (volume + ".tar")).open("rb") as stream:
            compose(
                host,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--entrypoint",
                "tar",
                "peertube",
                "-C",
                "/" + volume,
                "-xf",
                "-",
                stdin=stream,
            )
    compose(host, "up", "-d")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    b = sub.add_parser("backup")
    for field in ("host", "collection", "destination"):
        b.add_argument(field, type=Path)
    b.add_argument("--database", type=lambda s: Path(s).resolve())
    b.add_argument("--keep", type=int, default=None, help="Keep only the newest N backups in destination parent directory")
    b.add_argument("--postgres-container", default=None, help="Optional PostgreSQL container name to pg_dump in standalone mode")
    b.add_argument("--standalone", action="store_true", help="Back up CuePorch state without stopping PeerTube Compose services")
    b.add_argument("--lock-timeout", type=float, default=60.0, help="Seconds to wait for collection/.catalog.lock")
    r = sub.add_parser("restore")
    r.add_argument("snapshot", type=Path)
    r.add_argument("host", type=Path)
    r.add_argument("--port", type=int, default=29000)
    r.add_argument("--rtmp-port", type=int, default=21935)
    r.add_argument("--standalone", action="store_true", help="Restore CuePorch state into an unused directory without starting Docker Compose")
    args = parser.parse_args()
    if args.mode == "backup":
        backup(
            args.host,
            args.collection,
            args.database,
            args.destination,
            keep=args.keep,
            postgres_container=args.postgres_container,
            standalone=args.standalone,
            lock_timeout=args.lock_timeout,
        )
    else:
        restore(args.snapshot, args.host, args.port, args.rtmp_port, standalone=args.standalone)
