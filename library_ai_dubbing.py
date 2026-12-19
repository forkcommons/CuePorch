"""Local timed speech for the translated subtitles of one retained video cut."""

import base64
from html import unescape
import json
import os
from pathlib import Path
import re
import shutil
from subprocess import TimeoutExpired
import sys
from time import monotonic
import wave

from flask import abort

import library_audio
import library_caption_jobs
import library_languages
from library_privacy import playback
import local_model
from media_tools import LOCAL_FFMPEG, run_media, video_properties
import subtitles


STEP = "ai_dubbing"
RATE = 24000
BACKENDS = {"sapi": "Windows Speech", "flite": "Flite", "say": "macOS Speech"}
SAY = "/usr/bin/say"
# Restrict discovery to stock voices and known locales. Personal Voice and custom voices are excluded.
MAC_STOCK = {
    ("Samantha", "en-us"), ("Alex", "en-us"), ("Fred", "en-us"), ("Daniel", "en-gb"),
    ("Karen", "en-au"), ("Moira", "en-ie"), ("Tessa", "en-za"), ("Amelie", "fr-ca"),
    ("Thomas", "fr-fr"), ("Alice", "it-it"), ("Anna", "de-de"), ("Mónica", "es-es"),
    ("Monica", "es-es"), ("Jorge", "es-es"), ("Kyoko", "ja-jp"), ("Yuna", "ko-kr"),
}
FLITE_STOCK = {"awb": "en-gb", "kal": "en-us", "kal16": "en-us", "rms": "en-us", "slt": "en-us"}
SAY_VOICE = re.compile(r"^(.+?)\s+([a-z]{2,3}_[A-Z]{2})\s+#", re.MULTILINE)
FLITE_VOICE = re.compile(r"^\[Parsed_flite_0 [^\n]+?\] ([a-z0-9]+)\s*$", re.MULTILINE)
_FLITE_BACKEND_CACHE = {}
_VOICE_CACHE = {}
SAPI = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName System.Speech
$speech = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    $voices = @($speech.GetInstalledVoices() | Where-Object {
        $_.Enabled -and $_.VoiceInfo.Id -like 'TTS_MS_*' -and $_.VoiceInfo.Culture.Name
    } | ForEach-Object { $_.VoiceInfo })
    if (!$planFile) {
        $data = @($voices | ForEach-Object { @{id=$_.Id; label=$_.Name; language=$_.Culture.Name.ToLowerInvariant()} })
        ConvertTo-Json -InputObject $data -Compress
        return
    }
    $plan = Get-Content -LiteralPath $planFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $voice = $voices | Where-Object Id -CEQ $plan.voice | Select-Object -First 1
    if (!$voice) { throw 'Voice unavailable' }
    $speech.SelectVoice($voice.Name)
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(24000, 'Sixteen', 'Mono')
    $dir = Split-Path -LiteralPath $planFile
    for ($i = 0; $i -lt $plan.cues.Count; $i++) {
        $speech.SetOutputToWaveFile((Join-Path $dir "$i.wav"), $format)
        $speech.Speak([string]$plan.cues[$i])
        $speech.SetOutputToNull()
    }
} finally { $speech.Dispose() }
"""


def sapi(plan=None, stopping=None):
    path = base64.b64encode(str(plan).encode('utf8')).decode() if plan else ""
    preface = f"$planFile = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{path}'))\n"
    command = base64.b64encode((preface + SAPI).encode("utf-16-le")).decode()
    shell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = run_media([str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
                       timeout=1800 if plan else 15, stopping=stopping)
    if result.returncode:
        raise ValueError("The local Windows speech engine could not prepare this audio.")
    return result.stdout


def configured_engine():
    engine = os.getenv("CUEPORCH_LOCAL_DUBBING")
    return engine if (
        (engine == "sapi" and sys.platform == "win32")
        or (engine == "flite" and sys.platform.startswith("linux"))
        or (engine == "say" and sys.platform == "darwin")
    ) else None


def flite_backend(stopping=None):
    cached = _FLITE_BACKEND_CACHE.get("value")
    if cached is not None:
        return cached
    # A frozen installation places its media binary first; that build may omit Flite.
    paths = (shutil.which("ffmpeg"), shutil.which("ffmpeg", path=os.defpath))
    for path in dict.fromkeys(p for p in paths if p):
        if stopping is not None and stopping.is_set():
            raise InterruptedError("The service is closing.")
        command = [path, *LOCAL_FFMPEG[1:]]
        result = run_media([*command, "-hide_banner", "-f", "lavfi", "-i",
                            "flite=list_voices=1", "-f", "null", "-"], timeout=15, stopping=stopping)
        # FFmpeg exits from filter initialization after listing voices.
        names = FLITE_VOICE.findall(result.stderr.decode("utf8", errors="replace"))
        voices = [dict(id="flite:" + name, label="Flite " + name, language=FLITE_STOCK[name])
                  for name in names if name in FLITE_STOCK]
        if voices:
            if stopping is not None and stopping.is_set():
                raise InterruptedError("The service is closing.")
            value = (command, voices)
            _FLITE_BACKEND_CACHE["value"] = value
            return value
    if stopping is not None and stopping.is_set():
        raise InterruptedError("The service is closing.")
    raise ValueError("No installed FFmpeg provides stock Flite voices.")


def installed_voices(engine, stopping=None):
    if engine in _VOICE_CACHE:
        return _VOICE_CACHE[engine]
    found = []
    try:
        if engine == "sapi":
            found = json.loads(sapi(stopping=stopping))
        if engine == "flite":
            found = flite_backend(stopping)[1]
        if engine == "say":
            result = run_media([SAY, "-v", "?"], timeout=15, stopping=stopping)
            if not result.returncode:
                found = [dict(id="say:" + name, label=name, language=language)
                         for name, locale in SAY_VOICE.findall(result.stdout.decode("utf8", errors="replace"))
                         if (name, language := locale.lower().replace("_", "-")) in MAC_STOCK]
    except InterruptedError:
        raise
    except (ValueError, OSError, TimeoutExpired):
        pass
    if stopping is not None and stopping.is_set():
        raise InterruptedError("The service is closing.")
    _VOICE_CACHE[engine] = found
    return found


def voices(stopping=None):
    engine = configured_engine()
    return installed_voices(engine, stopping) if engine else []


def matching_voices(language, stopping=None):
    # A bare language tag can use any installed locale for that language.
    return [voice for voice in voices(stopping) if language in (voice["language"], voice["language"].split("-")[0])]


def existing_revision(work, language):
    existing = library_audio.get_track(library_audio.tracks_for(work), language, "dubbed")
    return existing["source"]["sha256"] if existing else ""


def matches_audio(track, result):
    return track and track["source"] == result["source"] and track["rendition"] == result["rendition"]


def speech_cues(root, job, duration):
    track = root / "objects" / job["source_digest"]
    if track.stat().st_size > 4 * 1024**2:
        raise ValueError("Use a subtitle file smaller than 4 MiB for dubbing.")
    cues = subtitles.parse(track.read_bytes(), "vtt")
    result = []
    previous = 0
    for cue in sorted(cues, key=lambda cue: cue["start"]):
        cleaned = " ".join(unescape(re.sub(r"<[^>]*>", "", cue["text"])).split())
        if not cleaned:
            continue
        start, end = cue["start"], cue["end"]
        if start < previous or end > duration:
            raise ValueError("Resolve overlapping cues and cues outside the video before dubbing.")
        result.append((start, end, cleaned))
        previous = end
    if not result or len(result) > 2000 or sum(len(text) for _, _, text in result) > 120_000:
        raise ValueError("Use a subtitle track with spoken text, up to 2,000 cues and 120,000 characters.")
    return result


def silence(target, frames):
    while frames > 0:
        batch = min(frames, RATE)
        target.writeframesraw(bytes(2 * batch))
        frames -= batch


def timed_audio(scratch, cues, duration_ms, target, stopping):
    with wave.open(str(target), "wb") as output:
        output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        position = 0
        for index, (start, end, _) in enumerate(cues):
            if stopping.is_set():
                raise InterruptedError("Dubbing was interrupted.")
            source = scratch / f"{index}.wav"
            with wave.open(str(source), "rb") as clip:
                if (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) != (1, 2, RATE):
                    raise ValueError("The local voice returned an unsupported audio format.")
                frames = clip.getnframes()
                samples = clip.readframes(frames)
            first, last = start * RATE // 1000, end * RATE // 1000
            window = last - first
            if frames > window:
                tempo = (frames / window) * 1.06
                if tempo > 2:
                    raise ValueError(f"Cue {index + 1} is too long for its time window. Shorten its text or extend it.")
                fitted = run_media([*LOCAL_FFMPEG, "-v", "error", "-i", str(source), "-af", f"atempo={tempo:.6f}",
                                    "-f", "s16le", "pipe:1"], timeout=30, stopping=stopping)
                samples = fitted.stdout
                if fitted.returncode or len(samples) > 2 * window:
                    raise ValueError(f"Cue {index + 1} could not fit its time window.")
            if not any(samples):
                raise ValueError(f"The local voice produced no speech for cue {index + 1}.")
            silence(output, first - position)
            output.writeframesraw(samples)
            position = first + len(samples) // 2
        silence(output, duration_ms * RATE // 1000 - position)


class Cancellation:
    def __init__(self, stopping, tx, job_id):
        self.stopping = stopping
        self.tx = tx
        self.job_id = job_id

    def is_set(self):
        if self.stopping.is_set():
            return True
        with self.tx() as con:
            state = con.execute("SELECT state FROM library_ai_draft WHERE id=?", (self.job_id,)).fetchone()
        return state["state"] == "cancelled"


def synthesize(engine, voice, texts, scratch, stopping):
    if engine == "sapi":
        plan = scratch / "speech.json"
        plan.write_text(json.dumps({"voice": voice, "cues": texts}, ensure_ascii=False), encoding="utf8")
        sapi(plan, stopping)
        return

    deadline = monotonic() + 1800
    textfile = scratch / "speech.txt"
    name = voice.split(":", 1)[1]
    for index, text in enumerate(texts):
        if stopping.is_set():
            raise InterruptedError("Dubbing was interrupted.")
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise ValueError("The local speech engine exceeded the dubbing time limit.")
        # Apple speech directives use double brackets. Submit plain dialogue only.
        textfile.write_text(re.sub(r"\[{2,}", "[", text) if engine == "say" else text, encoding="utf8")
        if engine == "flite":
            source = ["-f", "lavfi", "-i", f"flite=textfile=speech.txt:voice={name}"]
        else:
            voice_result = run_media([SAY, "-v", name, "-f", "speech.txt", "-o", "speech.aiff"],
                                     timeout=min(remaining, 30), stopping=stopping, cwd=scratch)
            if voice_result.returncode:
                raise ValueError(f"The macOS voice could not render cue {index + 1}.")
            source = ["-i", "speech.aiff"]
        command = flite_backend(stopping)[0] if engine == "flite" else LOCAL_FFMPEG
        result = run_media([*command, "-v", "error", *source, "-c:a", "pcm_s16le", "-ac", "1",
                            "-ar", str(RATE), f"{index}.wav"], timeout=min(remaining, 30),
                           stopping=stopping, cwd=scratch)
        if result.returncode:
            raise ValueError(f"The local voice could not render cue {index + 1}.")
        if engine == "say":
            (scratch / "speech.aiff").unlink()


def render(root, work, job, scratch, stopping):
    media = playback(work)
    digest = media.get("sha256") if media else None
    if not isinstance(digest, str) or not digest:
        raise ValueError("This cut has no local playback copy.")
    video = root / "objects" / digest
    duration = video_properties(video, stopping=stopping).get("duration")
    if not duration or duration > 7200:
        raise ValueError("Dubbing needs a retained playback copy of up to two hours.")
    duration_ms = round(duration * 1000)
    cues = speech_cues(root, job, duration_ms)
    voice = next((item for item in matching_voices(job["source_language"], stopping) if item["id"] == job["prompt"]), None)
    if voice is None:
        raise ValueError("The selected local voice is no longer available for this subtitle language.")
    engine = configured_engine()
    synthesize(engine, voice["id"], [text for _, _, text in cues], scratch, stopping)
    source, rendition = scratch / "dub.wav", scratch / "dub.mp4"
    timed_audio(scratch, cues, duration_ms, source, stopping)
    library_audio.render_audio(video, source, rendition, "wav", stopping=stopping)
    return dict(source=library_audio.object_info(source, "wav"), rendition=library_audio.object_info(rendition, "mp4"),
                voice=voice["label"], backend=BACKENDS[engine], cues=len(cues))


def save(root, work, job, result, remember_work):
    language = job["source_language"]

    def add(current, edit):
        if library_caption_jobs.translation_source(current, language) != job["source_digest"]:
            abort(409, "The subtitle track changed. Generate a new dub.")
        tracks = library_audio.tracks_for(current)
        existing = library_audio.get_track(tracks, language, "dubbed")
        if matches_audio(existing, result):
            return
        library_audio.ensure_revision(existing, job["baseline"])
        edit["audio"] = [track for track in tracks if track != existing] + [
            dict(language=language, kind="dubbed", source=result["source"], rendition=result["rendition"])
        ]

    prepared, _ = library_languages.stage_update(
        root, work["id"], job["version"], add, on_publish=remember_work,
    )
    local_model.defer_publication(prepared)
