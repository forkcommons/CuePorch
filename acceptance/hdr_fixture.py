"""Build and independently inspect real 10-bit HDR test bitstreams."""

import json

from media_tools import LOCAL_FFMPEG, run_media


def ffmpeg(*options):
    result = run_media([*LOCAL_FFMPEG, "-hide_banner", *map(str, options)], timeout=60)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result


def hevc_hdr_options(transfer="smpte2084", mastering=None):
    # Explicitly write the HEVC VUI as well as the MP4 colors. Some FFmpeg/x265
    # builds omit the bitstream primaries and transfer with output flags alone.
    params = f"pools=none:frame-threads=2:colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc"
    if mastering:
        params += f":hdr10=1:master-display={mastering}:max-cll=1000,400"
    return ("-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1", "-x265-params", params,
            "-color_range", "tv", "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", transfer)


def probe_color(source):
    result = run_media(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=pix_fmt,color_space,color_primaries,color_transfer", "-of", "json", str(source)],
                       timeout=10)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    stream, = json.loads(result.stdout)["streams"]
    return stream


def assert_hevc_vui(source, transfer):
    elementary = source.with_suffix(".hevc")
    ffmpeg("-v", "error", "-i", source, "-map", "0:v:0", "-c", "copy", "-bsf:v", "hevc_mp4toannexb",
           "-f", "hevc", elementary)
    expected = dict(pix_fmt="yuv420p10le", color_primaries="bt2020", color_space="bt2020nc", color_transfer=transfer)
    assert probe_color(source) == expected
    assert probe_color(elementary) == expected
