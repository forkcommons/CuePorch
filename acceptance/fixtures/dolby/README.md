
The fixture is a one-second, 320 x 180 FFmpeg test pattern with two synthesized tones. It contains no third-party media. The second audio track, container comment and x265 unregistered SEI exercise removal of ancillary material. The RPU is synthesized with dovi_tool 2.3.4 (MIT). Preparing viewer copies and running tests does not require dovi_tool.

To reproduce the same structure with recent FFmpeg/libx265 and dovi_tool, run these commands alongside rpu.json. Encoder versions can change the file bytes.

```sh
ffmpeg -f lavfi -i testsrc2=s=320x180:r=24:d=1 -c:v libx265 -preset ultrafast -pix_fmt yuv420p10le -x265-params 'log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:repeat-headers=1' -f hevc base.hevc
dovi_tool generate -j rpu.json -o rpu.bin
dovi_tool inject-rpu -i base.hevc --rpu-in rpu.bin -o dv.hevc
ffmpeg -i dv.hevc -f lavfi -i sine=frequency=440:duration=1 -f lavfi -i sine=frequency=880:duration=1 -map 0:v -map 1:a -map 2:a -c:v libx265 -preset ultrafast -pix_fmt yuv420p10le -dolbyvision 1 -x265-params 'log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:hrd=1:vbv-maxrate=8000:vbv-bufsize=8000:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)' -color_primaries bt2020 -color_trc smpte2084 -colorspace bt2020nc -strict unofficial -tag:v hvc1 -c:a aac -metadata comment=private-marker profile-8-1.mp4
```
