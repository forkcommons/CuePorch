"""A visual highlight request can distinguish shots with identical spoken words."""
import base64
from io import BytesIO
from hashlib import sha256
import json
import os
import subprocess

from PIL import Image

import library_ai_highlights
import local_model


def test_visual_request_selects_blue_shot_and_refines_previous_ranges(tmp_path, monkeypatch):
    objects = tmp_path / "objects"
    objects.mkdir()
    media = tmp_path / "two-shots.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=320x180:r=4:d=2",
                    "-f", "lavfi", "-i", "color=blue:s=320x180:r=4:d=2",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-c:v", "libx264",
                    "-threads", "1", str(media)], check=True, timeout=15)
    digest = sha256(media.read_bytes()).hexdigest()
    media.rename(objects / digest)
    work = {"files": [{"role": "original", "format": "mp4", "sha256": digest}]}
    cues = [{"start": 0, "end": 1800, "text": "Music"}, {"start": 2100, "end": 3900, "text": "Music"}]
    context = {"sample_frames": True, "previous_clips": [{"start": 0, "end": 1800}]}
    job = {"prompt":"Replace the earlier selection with only the shot showing blue. Include no red.",
           "highlight_context":json.dumps(context)}
    def inspect(prompt, schema, *, images=None, stopping=None):
        assert schema == library_ai_highlights.OUTPUT and "previous clip ranges" in prompt
        colors = [Image.open(BytesIO(base64.b64decode(jpeg))).convert("RGB").getpixel((20, 20)) for jpeg in images]
        assert colors[0][0] > 200 and colors[1][2] > 200
        return {"clips": [{"first":2, "last":2}]}
    if os.environ.get("CUEPORCH_TEST_VISION_MODEL"):
        monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", os.environ["CUEPORCH_TEST_VISION_MODEL"])
        monkeypatch.setenv("CUEPORCH_OLLAMA_HOST", "http://127.0.0.1:11434")
    else:
        monkeypatch.setattr(local_model, "generate", inspect)
    transcript = json.dumps([dict(cue=i, text="Music") for i in (1, 2)])
    result = library_ai_highlights.generate(tmp_path, work, job, cues, transcript)
    assert result["clips"] == [{"start": 2100, "end": 3900}]
