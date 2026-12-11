#!/usr/bin/env python3
"""Offline SDR conversion regression. --hardware also renders three sought HLS A/V batches."""
import argparse
from array import array
import json
from pathlib import Path
import subprocess
import sys
import tempfile

import segment


def run(*args, **kwargs):
    return subprocess.run([segment.FFMPEG, "-nostdin", "-hide_banner", "-v", "error", *map(str, args)],
                          check=True, **kwargs)


def chart(mode, siting):
    # Known grayscale and chromatic inputs, including saturated red. Give each
    # patch enough interior pixels to avoid downsampling transition boundaries.
    patches = [(16, 128, 128), (32, 128, 128), (128, 128, 128), (235, 128, 128),
               (100, 90, 170), (100, 200, 100), (81, 90, 240)]
    pq = [(64, 512, 512), (157, 512, 512), (432, 512, 512), (573, 512, 512),
          (386, 437, 562), (387, 606, 497), (409, 436, 608)]
    width, height = 32 * len(patches), 16
    eight = segment.eight_bit_source(mode)
    shift = 0 if eight else 8  # 8-to-10 expansion times P010 MSB alignment
    y = array("B" if eight else "H")
    uv = array(y.typecode)
    for luma, cb, cr in patches:
        y.extend([luma << shift] * 32)
        uv.extend([cb << shift, cr << shift] * 16)
    result = run("-f", "rawvideo", "-pix_fmt", "nv12" if eight else "p010le",
                 "-s", f"{width}x{height}", "-i", "-", "-vf", ",".join(segment.conversion_filters(mode, siting)),
                 "-pix_fmt", "p010le", "-c:v", "rawvideo", "-threads:v", "1", "-f", "rawvideo", "-",
                 input=y.tobytes() * height + uv.tobytes() * (height // 2), stdout=subprocess.PIPE)
    decoded = array("H")
    decoded.frombytes(result.stdout)
    assert len(decoded) == width * height * 3 // 2
    assert all(word & 63 == 0 for word in decoded)
    expected = pq if segment.CONVERSIONS[mode] == "pq10" else [[v * 4 for v in triple] for triple in patches]
    for i, triple in enumerate(expected):
        x = i * 32 + 16
        uv_index = width * height + width * (height // 4) + x
        actual = [decoded[p] >> 6 for p in (width * (height // 2) + x, uv_index, uv_index + 1)]
        assert max(abs(a - b) for a, b in zip(actual, triple)) <= (1 if expected is pq else 0), (mode, siting, actual, triple)


def source_validation():
    for mode in segment.CONVERSIONS:
        pix = "yuv420p" if segment.eight_bit_source(mode) else "yuv420p10le"
        record = dict(codec_name="hevc", chroma_location="left", pix_fmt=pix, color_range="tv",
                      color_space="bt709", color_transfer="bt709", color_primaries="bt709", interlaced_frame=0)
        assert segment.checked_color({"streams": [dict(record)], "frames": [dict(record)]}, mode)[1] == {}
        for field, value in [("color_transfer", "smpte2084"), ("color_range", "pc"),
                             ("color_primaries", "unknown"), ("color_space", None),
                             ("pix_fmt", "yuv444p"), ("side_data_list", [{"side_data_type": "Dolby Vision RPU Data"}]),
                             ("side_data_list", [{"side_data_type": segment.CLLI, "max_content": 1000, "max_average": 400}])]:
            for section in ("streams", "frames"):
                candidate = {"streams": [dict(record)], "frames": [dict(record)]}
                candidate[section][0][field] = value
                try:
                    segment.checked_color(candidate, mode)
                except ValueError:
                    continue
                raise AssertionError((mode, section, field, value))


def hardware(directory):
    for depth in (8, 10):
        source = directory / f"test-{depth}.mp4"
        tags = "colorprim=bt709:transfer=bt709:colormatrix=bt709"
        encoder = ["-c:v", "libx264", "-preset", "ultrafast", "-x264-params", tags] if depth == 8 else [
            "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", f"pools=2:frame-threads=2:log-level=error:{tags}"]
        run("-f", "lavfi", "-i", "testsrc2=s=854x480:r=24", "-f", "lavfi", "-i", "sine=f=997:r=48000",
            "-t", "3", "-pix_fmt", "yuv420p" if depth == 8 else "yuv420p10le", *encoder, "-g", "24",
            "-color_range", "tv", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
            "-c:a", "aac", source)
        for mode in segment.CONVERSIONS:
            if segment.eight_bit_source(mode) != (depth == 8):
                continue
            args = [sys.executable, str(Path(segment.__file__).resolve())]
            subprocess.run([*args, "--check-source", str(source), "--video-mode", mode], check=True)
            out = directory / mode
            out.mkdir()
            spec = dict(SourcePath=str(source), VideoMode=mode, VideoIndex=0, AudioIndex=1, Width=854, Height=480,
                        OutputWidth=1280, OutputHeight=720, InputFpsNum=24, InputFpsDen=1, OutputFpsNum=60,
                        OutputFpsDen=1, SegmentFrames=60, DurationTicks=30000000, VideoBitrate=5000000)
            specfile = out / "spec.json"
            specfile.write_text(json.dumps(spec))
            subprocess.run([*args, "--spec", str(specfile), "--index", "1", "--count", "2",
                            "--output", str(out / "1.ts")], check=True)
            assert all((out / f"{index}.ts").stat().st_size > 0 for index in (1, 2))
            print(f"{mode}: source probe, two sought 60-frame Main10/AAC segments verified", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware", action="store_true")
    options = parser.parse_args()
    for name in segment.CONVERSIONS:
        for loc in segment.SITING:
            chart(name, loc)
    source_validation()
    print("Six raw chart cases and source rejection checks passed", flush=True)
    if options.hardware:
        with tempfile.TemporaryDirectory(prefix="metalfin-sdr-conversion-") as folder:
            hardware(Path(folder))
