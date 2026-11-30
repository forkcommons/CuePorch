"""Source acceptance for protected CMAF and actual Clear Key playback."""

from base64 import urlsafe_b64encode
from io import BytesIO
from pathlib import Path
from secrets import token_bytes
from unittest.mock import patch
from xml.etree import ElementTree as ET

from flask import Flask, jsonify, request, send_from_directory
from PIL import Image
from playwright.sync_api import sync_playwright
import pytest
from werkzeug.serving import make_server

from browser import chromium
from test_drive_import import QuietHandler, service_worker

from media_tools import LOCAL_FFMPEG, run_media
import protected_dash_media as protected


def build_fixture(path, include_audio=True, color="0xdd2040"):
    audio = ["-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000"] if include_audio else []
    result = run_media([
        *LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=160x96:r=24",
        *audio, "-t", "5",
        "-c:v", "libx264", "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path),
    ], timeout=20)
    assert result.returncode == 0


def url64(data):
    return urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


HARNESS = """async ({types, paths, decision}) => {
  const video = document.querySelector('video');
  const audio = new AudioContext();
  const analyser = audio.createAnalyser();
  const sink = audio.createGain();
  sink.gain.value = 0;
  audio.createMediaElementSource(video).connect(analyser);
  analyser.connect(sink).connect(audio.destination);
  await audio.resume();

  const access = await navigator.requestMediaKeySystemAccess('org.w3.clearkey', [{
    initDataTypes: ['cenc'],
    videoCapabilities: [{contentType: types[0]}],
    audioCapabilities: [{contentType: types[1]}],
    sessionTypes: ['temporary'],
  }]);
  const keys = await access.createMediaKeys();
  await video.setMediaKeys(keys);
  window.playbackProof = {licenses: 0, licensed: false, frames: 0, error: null, frequency: null};
  const proof = window.playbackProof;
  let licensing = false;
  video.addEventListener('error', () => { proof.error = video.error?.code; });
  video.addEventListener('encrypted', async event => {
    if (licensing) return;
    licensing = true;
    try {
      const session = keys.createSession();
      session.addEventListener('message', async message => {
        const result = await fetch('/license/' + decision, {method: 'POST', body: message.message});
        proof.licenses = result.status;
        if (result.ok) {
          await session.update(await result.arrayBuffer());
          proof.licensed = true;
        }
      });
      await session.generateRequest(event.initDataType, event.initData);
    } catch (error) { proof.error = error.name; }
  });
  const media = new MediaSource();
  video.src = URL.createObjectURL(media);
  await new Promise(resolve => media.addEventListener('sourceopen', resolve, {once: true}));
  function inspect() {
    proof.frames += 1;
    const spectrum = new Uint8Array(analyser.frequencyBinCount);
    analyser.getByteFrequencyData(spectrum);
    let peak = 0;
    for (let i = 1; i < spectrum.length; i++) if (spectrum[i] > spectrum[peak]) peak = i;
    if (spectrum[peak] > 40) proof.frequency = peak * audio.sampleRate / analyser.fftSize;
    video.requestVideoFrameCallback(inspect);
  }
  video.requestVideoFrameCallback(inspect);
  const buffers = types.map(type => media.addSourceBuffer(type));
  function append(buffer, data) {
    return new Promise((resolve, reject) => {
      buffer.addEventListener('updateend', resolve, {once: true});
      buffer.addEventListener('error', reject, {once: true});
      buffer.appendBuffer(data);
    });
  }
  void Promise.all(buffers.map(async (buffer, index) => {
    for (const path of paths[index]) {
      const response = await fetch('/media/' + path);
      if (!response.ok) throw new Error('Media fixture returned ' + response.status);
      await append(buffer, await response.arrayBuffer());
    }
  })).then(() => {
    if (media.readyState === 'open') media.endOfStream();
  }).catch(() => { proof.error ||= 'append'; });
  void video.play().catch(() => {});
}"""


def test_protected_cmaf_requires_license_and_renders_original_picture_and_sound(tmp_path):
    source = tmp_path / "source.mp4"
    build_fixture(source)
    destination = tmp_path / "protected" / "generation"
    generation = protected.package(source, destination)
    manifest = ET.parse(destination / "dash.mpd")
    sets = manifest.findall(f".//{{{protected.MPD}}}AdaptationSet")
    assert len(sets) == 2
    types, paths = [], []
    expected_files = {"dash.mpd"}
    for adaptation in sets:
        rep = adaptation.find(f"{{{protected.MPD}}}Representation")
        kid_attr = f"{{{protected.CENC}}}default_KID"
        declared = adaptation.find(f"{{{protected.MPD}}}ContentProtection")
        assert declared.get(kid_attr) == str(protected.UUID(bytes=generation.kid))
        identity = rep.attrib["id"]
        types.append(f'{rep.attrib["mimeType"]}; codecs="{rep.attrib["codecs"]}"')
        init = f"init-stream{identity}.m4s"
        fragments = sorted(path.name for path in destination.glob(f"chunk-stream{identity}-*.m4s"))
        assert len(fragments) >= 2
        assert b"tenc" in (destination / init).read_bytes()
        assert all(b"senc" in (destination / name).read_bytes() for name in fragments)
        paths.append([init, *fragments])
        expected_files.update(paths[-1])
    assert {file.name for file in destination.iterdir()} == expected_files
    key_forms = (generation.key, generation.key.hex().encode(), url64(generation.key).encode())
    key_artifact_found = any(form in data for data in map(Path.read_bytes, destination.iterdir()) for form in key_forms)
    assert not key_artifact_found
    assert not list(destination.parent.glob(".protected-*"))

    app = Flask("local-clear-key")
    expected = url64(generation.kid)
    wrong_key = token_bytes(16)

    @app.get("/")
    def harness():
        return "<!doctype html><video playsinline></video>"

    @app.get("/media/<name>")
    def artifact(name):
        if name not in expected_files:
            return "", 404
        return send_from_directory(destination, name, mimetype="application/octet-stream")

    @app.post("/license/<decision>")
    def license_reply(decision):
        message = request.get_json(force=True)
        if decision not in ("authorized", "wrong") or message.get("kids") != [expected]:
            return "", 403
        key = generation.key if decision == "authorized" else wrong_key
        response = jsonify(keys=[{"kty": "oct", "kid": expected, "k": url64(key)}], type="temporary")
        response.cache_control.no_store = True
        return response

    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    options = {"types": types, "paths": paths}
    with service_worker(server), sync_playwright() as playwright, chromium(
        playwright, args=["--autoplay-policy=no-user-gesture-required"]
    ) as browser:
        for decision in ("denied", "wrong", "authorized"):
            with browser.new_context() as context:
                page = context.new_page()
                page.goto(f"http://127.0.0.1:{server.server_port}/")
                page.evaluate(HARNESS, options | {"decision": decision})
                page.wait_for_function("window.playbackProof?.licenses", timeout=8000)
                if decision == "authorized":
                    page.wait_for_function("window.playbackProof.frames >= 4 && window.playbackProof.frequency",
                                           timeout=10000)
                    proof = page.evaluate("window.playbackProof")
                    with Image.open(BytesIO(page.locator("video").screenshot())) as display:
                        red, green, blue = display.convert("RGB").getpixel((display.width // 2, display.height // 2))
                    assert red > 170 and green < 65 and 30 <= blue <= 95
                    assert abs(proof["frequency"] - 880) < 45
                else:
                    if decision == "wrong":
                        page.wait_for_function("window.playbackProof.licensed", timeout=8000)
                    # Give the decoder time to attempt playback with the wrong key.
                    page.wait_for_timeout(1000)
                    proof = page.evaluate("window.playbackProof")
                    assert proof["licenses"] == (403 if decision == "denied" else 200)
                    assert proof["frames"] == 0


def test_failed_encryption_discards_partial_generation(tmp_path):
    source = tmp_path / "source.mp4"
    build_fixture(source)
    destination = tmp_path / "protected" / "generation"
    saved = protected.protected_fragment
    calls = 0

    def fail_after_first(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("Injected fragment failure.")
        return saved(*args)

    with patch.object(protected, "protected_fragment", side_effect=fail_after_first):
        with pytest.raises(ValueError, match="Injected fragment failure"):
            protected.package(source, destination)
    assert calls == 2
    assert not destination.exists()
    assert not list(destination.parent.iterdir())


def test_clear_cleanup_failure_leaves_destination_available_for_retry(tmp_path):
    source = tmp_path / "clean.mp4"
    build_fixture(source)
    destination = tmp_path / "protected" / "generation"
    original = protected.TemporaryDirectory.__exit__

    def lock_failure(directory, *args):
        original(directory, *args)
        raise PermissionError("Unable to release clear staging")

    with patch.object(protected.TemporaryDirectory, "__exit__", lock_failure):
        with pytest.raises(PermissionError, match="clear staging"):
            protected.package(source, destination)
    assert not list(destination.parent.iterdir())
    credentials = protected.package(source, destination)
    assert (destination / "dash.mpd").is_file()
    assert len(credentials.key) == 16

def test_each_video_only_generation_has_a_distinct_key_and_kid(tmp_path):
    source = tmp_path / "silent.mp4"
    build_fixture(source, include_audio=False)
    first = protected.package(source, tmp_path / "one")
    second = protected.package(source, tmp_path / "two")
    same_key = first.key == second.key
    assert not same_key
    assert first.kid != second.kid
    assert len(first.key) == len(first.kid) == 16
    manifest = ET.parse(tmp_path / "one" / "dash.mpd")
    assert len(manifest.findall(f".//{{{protected.MPD}}}AdaptationSet")) == 1
