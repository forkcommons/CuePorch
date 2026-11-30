"""Local timed speech for the translated subtitles of one retained video cut."""

import base64
from functools import lru_cache
from html import unescape
import json
import os
from pathlib import Path
import re
from subprocess import TimeoutExpired
import wave

from flask import abort

import library_audio
import library_caption_jobs
import library_languages
from library_privacy import playback
from media_tools import LOCAL_FFMPEG, run_media, video_properties
import subtitles


STEP = "ai_dubbing"
RATE = 24000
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


@lru_cache(maxsize=1)
def installed_voices():
    try:
        return json.loads(sapi())
    except (ValueError, OSError, TimeoutExpired):
        return []


def voices():
    return installed_voices() if os.name == "nt" and os.getenv("CUEPORCH_LOCAL_DUBBING") == "sapi" else []


def matching_voices(language):
    # A bare language tag can use any installed locale for that language.
    return [voice for voice in voices() if language in (voice["language"], voice["language"].split("-")[0])]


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


def render(root, work, job, scratch, stopping):
    media = playback(work)
    if not media:
        raise ValueError("This cut has no local playback copy.")
    video = root / "objects" / media["sha256"]
    duration = video_properties(video).get("duration")
    if not duration or duration > 7200:
        raise ValueError("Dubbing needs a retained playback copy of up to two hours.")
    duration_ms = round(duration * 1000)
    cues = speech_cues(root, job, duration_ms)
    voice = next((item for item in matching_voices(job["source_language"]) if item["id"] == job["prompt"]), None)
    if voice is None:
        raise ValueError("The selected local voice is no longer available for this subtitle language.")
    plan = scratch / "speech.json"
    plan.write_text(json.dumps({"voice": voice["id"], "cues": [text for _, _, text in cues]}, ensure_ascii=False),
                    encoding="utf8")
    sapi(plan, stopping)
    source, rendition = scratch / "dub.wav", scratch / "dub.mp4"
    timed_audio(scratch, cues, duration_ms, source, stopping)
    library_audio.render_audio(video, source, rendition, "wav", stopping=stopping)
    return dict(source=library_audio.object_info(source, "wav"), rendition=library_audio.object_info(rendition, "mp4"),
                voice=voice["label"], cues=len(cues))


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

    remember_work(library_languages.update(root, work["id"], job["version"], add))
