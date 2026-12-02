"""Compare a released HLS replay with the exact finalized encoder fragments."""

from hashlib import sha256
import subprocess


def decode_tracks(ffmpeg, video_input, audio_input, *, input_options=()):
    def decode(address, *options):
        return subprocess.run(
            [str(ffmpeg), "-nostdin", "-v", "error", *input_options, "-i", str(address), *options, "-"],
            check=True, capture_output=True, timeout=45,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout

    video = decode(video_input, "-map", "0:v:0", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough", "-f", "rawvideo")
    audio = decode(audio_input, "-map", "0:a:0", "-ac", "1", "-ar", "48000", "-f", "s16le")
    return video, audio


def check_replay_fidelity(ffmpeg, encoded, replay_url, expected_frames, frames_per_second, certificate=None):
    def concatenate(track):
        # Read the encoder's actual finalized fragments, including a final
        # short AAC fragment that can be omitted by the DASH demuxer.
        segments = sorted(encoded.glob(f"chunk-stream{track}-*.m4s"))
        assert segments, f"Encoder emitted no fragments for track {track}."
        destination = encoded / f"fingerprint-track-{track}.mp4"
        with destination.open("wb") as output:
            for part in [encoded / f"init-stream{track}.m4s", *segments]:
                output.write(part.read_bytes())
        return destination

    original_frames, original_audio = decode_tracks(ffmpeg, concatenate(0), concatenate(1))
    frame_bytes = 320 * 180 * 3 // 2
    assert len(original_frames) == expected_frames * frame_bytes
    audio_samples = len(original_audio) // 2
    expected_seconds = expected_frames / frames_per_second
    assert abs(audio_samples / 48000 - expected_seconds) <= .12, (
        f"Encoder emitted {audio_samples} samples for a {expected_seconds:.2f}s fixture."
    )
    protocols = ("-protocol_whitelist", "http,https,tcp,tls,crypto")
    if certificate:
        protocols += ("-tls_verify", "1", "-ca_file", str(certificate))
    frames, audio = decode_tracks(ffmpeg, replay_url, replay_url, input_options=protocols)
    assert len(frames) == len(original_frames), "Replay lost or added video frames."
    assert len(audio) == len(original_audio), "Replay lost or added audio samples."
    video_hash = sha256(frames).hexdigest()
    audio_hash = sha256(audio).hexdigest()
    assert video_hash == sha256(original_frames).hexdigest(), "Replay video frames differ from encoder input."
    assert audio_hash == sha256(original_audio).hexdigest(), "Replay audio samples differ from encoder input."
    return {"frames": expected_frames, "mono_48khz_samples": audio_samples,
            "video_yuv420p_sha256": video_hash, "audio_s16le_sha256": audio_hash}
