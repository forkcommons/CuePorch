"""Keep video and interpreter audio synchronized as encoder changes roll off."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace

from event_audio import timed_fragments
from event_capture import Studio
from event_interpreter_timing import AlignedAudio, paired_playlists


class InterpreterPlaylistTest(unittest.TestCase):
    def test_published_rendition_remains_available_during_encoder_switch(self):
        with TemporaryDirectory() as directory:
            mixer = AlignedAudio(primary=None)
            mixer.path = Path(directory)
            master = mixer.path / "master.m3u8"
            self.assertFalse(mixer.available())
            master.write_text("#EXTM3U\n", encoding="ascii")
            os.utime(master, (0, 0))
            self.assertTrue(mixer.available())
            mixer.path = None
            self.assertFalse(mixer.available())

    def test_existing_program_url_remains_scoped_during_encoder_switch(self):
        studio = Studio(Path("workspace.sqlite"), tx=None)
        source = SimpleNamespace(identity="program", live=lambda: False)
        room = SimpleNamespace(stop=Event(), done=Event(), playback=source)
        studio.active["event", 1] = room
        self.assertIsNone(studio.playback("event", 1))
        self.assertIsNone(studio.playback("event", 1, "different"))
        self.assertIs(source, studio.playback("event", 1, "program"))
        room.stop.set()
        self.assertIsNone(studio.playback("event", 1, "program"))

    def test_rolling_window_preserves_encoder_discontinuity_numbers(self):
        lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:1", "#EXT-X-MEDIA-SEQUENCE:10",
                 "#EXT-X-DISCONTINUITY-SEQUENCE:4"]
        for number in range(10, 14):
            if number in (11, 13):
                lines.append("#EXT-X-DISCONTINUITY")
            lines.extend((f"#EXT-X-PROGRAM-DATE-TIME:2026-01-01T00:00:{number:02d}Z",
                          "#EXTINF:1.0,", f"0-{number:09d}.ts"))
        source = "\n".join(lines) + "\n"
        fragments = list(timed_fragments(source))
        for selected, base, boundary in ((fragments[1:3], 4, 11), (fragments[2:], 5, 13)):
            _, video, audio = paired_playlists(source, selected, "es", "Spanish")
            self.assertEqual(video, audio.replace("\n1-", "\n0-"))
            self.assertIn(f"#EXT-X-DISCONTINUITY-SEQUENCE:{base}\n", video)
            self.assertEqual(video.splitlines().count("#EXT-X-DISCONTINUITY"), 1)
            self.assertIn(f"#EXT-X-DISCONTINUITY\n#EXTINF:1.000000,\n0-{boundary:09d}.ts\n", video)
