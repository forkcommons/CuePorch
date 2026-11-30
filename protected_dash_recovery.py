"""Recover the completed, database-referenced protected DASH generations."""

from pathlib import Path
import re
from shutil import copy2
from xml.etree.ElementTree import ParseError

from live_slide_recovery import has_table


FOLDER = "protected-dash"
GENERATION = re.compile(r"[0-9a-f]{32}")


def copy_generations(database, source, destination, verified=None):
    tables = [table for table in ("library_protected_media", "library_protected_cut") if has_table(database, table)]
    if not tables:
        return
    from protected_dash_media import CHUNK, INIT, protected_manifest

    queries = [f"SELECT DISTINCT generation FROM {table} WHERE generation IS NOT NULL" for table in tables]
    rows = database.execute(" UNION ".join(queries))
    for (generation,) in rows:
        if not isinstance(generation, str) or not GENERATION.fullmatch(generation):
            raise ValueError("Invalid protected generation in the institutional database.")
        prefix = Path(FOLDER) / generation
        folder = source / prefix
        if (not folder.is_dir() or folder.is_symlink() or folder.parent.is_symlink()
                or any(not path.is_file() or path.is_symlink() for path in folder.iterdir())):
            raise ValueError(f"Missing or invalid protected generation {generation}.")
        files = {path.name for path in folder.iterdir()}
        try:
            _, representations = protected_manifest(folder / "dash.mpd", bytes(16))
        except (OSError, ValueError, ParseError) as exc:
            raise ValueError(f"Invalid DASH manifest for protected generation {generation}.") from exc
        expected = {"dash.mpd", *(INIT.replace("$RepresentationID$", track) for track in representations)}
        segments = {track: set() for track in representations}
        for name in files - expected:
            match = CHUNK.fullmatch(name)
            if match and match[1] in segments:
                track, number = match[1], int(match[2])
                if name == f"chunk-stream{track}-{number:05d}.m4s":
                    segments[track].add(number)
        if (not expected <= files or len(files) != len(expected) + sum(map(len, segments.values()))
                or any(len(segments[track]) != count or min(segments[track]) != 1 or max(segments[track]) != count
                       for track, (_, count) in representations.items())):
            raise ValueError(f"Incomplete protected generation {generation}.")
        if verified is not None and any((prefix / name).as_posix() not in verified for name in files):
            raise ValueError(f"Protected generation {generation} is missing files from the snapshot manifest.")
        target = destination / prefix
        target.mkdir(mode=0o700, parents=True)
        for name in files:
            copy2(folder / name, target / name)
