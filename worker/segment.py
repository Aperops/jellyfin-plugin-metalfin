#!/usr/bin/python3
"""Render a bounded run of independent HLS transport-stream segments from a trusted server spec."""
import argparse
from array import array
import json
import math
import os
import struct
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from fractions import Fraction


FFMPEG = "/Applications/Jellyfin.app/Contents/MacOS/ffmpeg"
RATE = 48000
AAC_FRAME = 1024
CLOCK = 90000
PTS_WRAP = 1 << 33
cancelled = False

# Ordered as primaries, transfer and non-constant-luminance matrix. HEVC VUI
# numbers follow H.273. The hardware encoder sometimes omits transfer/primaries
# from the SPS even when its input and codec context carry the correct values.
COLOR = {
    "sdr10": ("bt709", "bt709", "bt709", 1, 1, 1),
    "pq10": ("bt2020", "smpte2084", "bt2020nc", 9, 16, 9),
    "hlg10": ("bt2020", "arib-std-b67", "bt2020nc", 9, 18, 9),
}
# The native helper consumes the destination P010 encoding. zimg performs each
# requested conversion before the first motion estimate or spatial resample.
CONVERSIONS = {
    "sdr8_to_sdr10": "sdr10",
    "sdr8_to_pq10": "pq10",
    "sdr10_to_pq10": "pq10",
}
MAIN10 = (*COLOR, *CONVERSIONS)
COLOR_FIELDS = ("color_primaries", "color_transfer", "color_space")
SITING = {"left": 0, "topleft": 2}
MDCV = "Mastering display metadata"
CLLI = "Content light level metadata"


def demux_format(path):
    # Tiny test segments and short final TS segments may not contain enough
    # sync packets for libavformat's container auto-detection.
    return ["-f", "mpegts"] if path.suffix.lower() == ".ts" else []


def start_json_probe(probe, args, pipeline, output):
    return pipeline.start("media probe", [probe, "-v", "error", "-protocol_whitelist", "file",
                          *args, "-of", "json"], stdout=output, stdin=subprocess.DEVNULL)


def read_json_probe(proc, pipeline, output):
    pipeline.wait(lambda: proc.poll() is not None)
    if proc.returncode:
        raise pipeline.failure("media probe", proc)
    output.seek(0)
    return json.load(output)


def probe_json(probe, args, pipeline):
    with tempfile.TemporaryFile() as output:
        return read_json_probe(start_json_probe(probe, args, pipeline, output), pipeline, output)


def run_stage(pipeline, stage, command, stdin=subprocess.DEVNULL):
    proc = pipeline.start(stage, command, stdin=stdin, stdout=subprocess.DEVNULL)
    pipeline.wait(lambda: proc.poll() is not None)
    if proc.returncode:
        raise pipeline.failure(stage, proc)


def static_sei(entries):
    # HEVC D.2.28/.35: fixed-point G,B,R,W xy then max/min luminance,
    # and two 16-bit integer light levels. Never synthesize mastering values.
    result = {}
    for side in entries:
        kind = side["side_data_type"]
        if kind == MDCV:
            xy = [Fraction(side[c + "_" + axis]) * 50000
                  for c in ("green", "blue", "red", "white_point") for axis in ("x", "y")]
            luminance = [Fraction(side[k + "_luminance"]) * 10000 for k in ("max", "min")]
            if any(n.denominator != 1 for n in xy + luminance):
                raise ValueError("mastering metadata cannot be represented exactly")
            result[137] = struct.pack(">8H2I", *(int(n) for n in xy + luminance))
        elif kind == CLLI:
            result[144] = struct.pack(">HH", side["max_content"], side["max_average"])
        elif any(mark in kind.lower() for mark in ("dovi", "dolby vision", "2094", "dynamic hdr",
                                                   "vivid", "alternative transfer", "ambient viewing")):
            raise ValueError("unsupported HDR side data")
    return result


def color_probe_fields():
    # Keep only fields required to verify static HDR and reject dynamic
    # metadata. A Dolby Vision frame's full mapping arrays can be sizeable.
    side_fields = ("side_data_type,red_x,red_y,green_x,green_y,blue_x,blue_y,white_point_x,white_point_y,"
                   "max_luminance,min_luminance,max_content,max_average")
    return ("stream=index,codec_name,codec_tag_string,profile,level,width,height,pix_fmt,chroma_location,color_range,color_space,color_transfer,color_primaries:"
              f"stream_side_data={side_fields}:"
              "frame=pix_fmt,chroma_location,interlaced_frame,color_range,color_space,color_transfer,color_primaries,best_effort_timestamp_time:"
              f"frame_side_data={side_fields}")


def color_probe_args(path, video, interval, include_start=False):
    fields = color_probe_fields() + (":format=start_time" if include_start else "")
    return ["-threads", "4", "-select_streams", str(video), "-read_intervals", interval, "-show_streams", "-show_frames",
            "-show_entries", fields, *demux_format(path), str(path)]


def inspect_color(probe, path, video, mode, pipeline, interval="%+#24"):
    return checked_color(probe_json(probe, color_probe_args(path, video, interval), pipeline), mode)


def check_thumbnail_color(probe, path, video, mode, pipeline, position_ms):
    header = probe_json(probe, ["-show_entries", "format=start_time", *demux_format(path), str(path)], pipeline)
    target = Fraction(header["format"].get("start_time", "0")) + Fraction(position_ms, 1000)
    interval = f"{seconds(target)}%{seconds(target + Fraction(1, 2))}"
    data = probe_json(probe, color_probe_args(path, video, interval), pipeline)
    checked_color(data, mode)
    if not any(Fraction(frame["best_effort_timestamp_time"]) >= target for frame in data["frames"]):
        raise ValueError("could not verify color at the requested preview position")


def source_location(stream, frames, mode):
    candidates = {record.get("chroma_location") for record in frames}
    candidates.add(stream.get("chroma_location"))
    candidates -= {None, "unknown", "unspecified"}
    if len(candidates) == 1 and next(iter(candidates)) in SITING:
        return next(iter(candidates))
    # AV1 allows UNKNOWN chroma_sample_position. For limited-range BT.709
    # SDR only, use conventional left siting if neither stream nor frames
    # identify a location. HDR requires an identified sample location.
    if not candidates and mode == "sdr10" and stream.get("codec_name") == "av1":
        return "left"
    raise ValueError("unsupported or inconsistent chroma sample location")


def eight_bit_source(mode):
    return mode in ("sdr8", "sdr8_to_sdr10", "sdr8_to_pq10")


def conversion_filters(mode, location, width=None, height=None):
    # Specify planar formats on both sides of zimg. Otherwise FFmpeg can
    # negotiate an 8-bit conversion while packing the output as P010.
    planar = "yuv420p" if eight_bit_source(mode) else "yuv420p10le"
    target = COLOR[CONVERSIONS[mode]]
    zscale = ("zscale=primariesin=bt709:transferin=bt709:matrixin=bt709:rangein=limited:"
              f"primaries={target[0]}:transfer={target[1]}:matrix={target[2]}:range=limited:"
              f"chromalin={location}:chromal={location}:dither=none")
    if CONVERSIONS[mode] == "pq10":
        # zimg linearizes display-referred SDR, transforms linear-light RGB
        # primaries, then applies ST 2084. Reference white maps to 203 cd/m².
        zscale += ":npl=203"
    if width is not None:
        zscale += f":w={width}:h={height}:filter=bicubic"
    return [f"format={planar}", zscale, "format=yuv420p10le", "format=p010le"]


def checked_color(data, mode):
    streams, frames = data.get("streams", []), data.get("frames", [])
    if len(streams) != 1 or not frames:
        raise ValueError("could not verify video color")
    stream = streams[0]
    if stream.get("codec_tag_string", "").lower() in ("dvh1", "dvhe"):
        raise ValueError("unsupported Dolby Vision stream")
    codecs = ("h264", "hevc", "av1") if eight_bit_source(mode) else ("hevc", "av1")
    if stream.get("codec_name") not in codecs:
        raise ValueError("unsupported input codec")
    stream["processing_chroma_location"] = source_location(stream, frames, mode)
    expected = COLOR["sdr10" if mode in CONVERSIONS else mode][:3]
    pixel_format = "yuv420p" if eight_bit_source(mode) else "yuv420p10le"
    if mode in CONVERSIONS and (tuple(stream.get(k) for k in COLOR_FIELDS) != expected
                                or stream.get("color_range") != "tv" or stream.get("pix_fmt") != pixel_format):
        raise ValueError("conversion requires explicit BT.709 limited-range 4:2:0 SDR")
    base = static_sei(stream.get("side_data_list", []))
    metadata = None
    for frame in frames:
        if (frame.get("pix_fmt") != pixel_format or frame.get("interlaced_frame") != 0
                or frame.get("color_range") != "tv"
                or tuple(frame.get(k) for k in COLOR_FIELDS) != expected):
            raise ValueError("unsupported frame color or format")
        frame_metadata = static_sei(frame.get("side_data_list", []))
        if any(key in base and base[key] != value for key, value in frame_metadata.items()):
            raise ValueError("conflicting container and bitstream HDR metadata")
        current = dict(base)  # include container-only mastering information
        current.update(frame_metadata)
        if metadata is not None and current != metadata:
            raise ValueError("varying HDR mastering or light metadata")
        metadata = current
    if (mode == "sdr10" or mode in CONVERSIONS) and metadata:
        raise ValueError("HDR metadata on SDR source")
    return stream, metadata


def sei_nal(metadata):
    payload = bytearray()
    for kind, data in sorted(metadata.items()):
        payload.extend((kind, len(data)))
        payload.extend(data)
    payload.append(0x80)  # rbsp_trailing_bits
    escaped = bytearray()
    zeros = 0
    for value in payload:
        if zeros >= 2 and value <= 3:
            escaped.append(3)
            zeros = 0
        escaped.append(value)
        zeros = zeros + 1 if value == 0 else 0
    return b"\0\0\0\x01\x4e\x01" + escaped


def integer(spec, name, low, high):
    value = spec[name]
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"invalid {name}")
    return value


def seconds(value):
    return f"{float(value):.9f}"


def fraction_text(value):
    return f"{value.numerator}/{value.denominator}"


class Window:
    def __init__(self, spec, index, count=1):
        self.mode = spec.get("VideoMode", "sdr8")
        if self.mode not in ("sdr8", *MAIN10):
            raise ValueError("unsupported video mode")
        self.location = "left"
        self.output_mode = CONVERSIONS.get(self.mode, self.mode)
        self.pix_fmt = "nv12" if eight_bit_source(self.mode) else "p010le"
        self.source = Path(spec["SourcePath"])
        if not self.source.is_absolute() or not self.source.is_file():
            raise ValueError("source must be a local regular file")
        self.ffmpeg = spec.get("FfmpegPath", FFMPEG)
        self.probe = spec.get("FfprobePath", str(Path(self.ffmpeg).with_name("ffprobe")))
        self.native = spec.get("NativePath", str(Path(__file__).resolve().parents[1] / "native/jellyfin-metalfin-vt"))
        self.width, self.height, self.out_width, self.out_height = (
            integer(spec, name, 2, 4096) for name in ("Width", "Height", "OutputWidth", "OutputHeight"))
        if any(n % 2 for n in (self.width, self.height, self.out_width, self.out_height)):
            raise ValueError("4:2:0 requires even dimensions")
        self.infps, self.outfps = (
            Fraction(integer(spec, prefix+"FpsNum", 1, 240000), integer(spec, prefix+"FpsDen", 1, 100000))
            for prefix in ("Input", "Output"))
        if not 1 <= self.infps <= self.outfps <= 60:
            raise ValueError("unsupported frame rates")
        self.video = integer(spec, "VideoIndex", 0, 65535)
        self.audio = None if spec.get("AudioIndex") is None else integer(spec, "AudioIndex", 0, 65535)
        self.bitrate = integer(spec, "VideoBitrate", 50000, 200000000)
        if self.mode in MAIN10 and (self.out_width > 1920 or self.out_height > 1080 or self.bitrate > 20000000):
            raise ValueError("HEVC output exceeds Main tier level 4.1")
        segment_frames = integer(spec, "SegmentFrames", 1, 600)
        duration = Fraction(integer(spec, "DurationTicks", 1, 10**15), 10000000)
        total = math.ceil(duration * self.outfps)
        self.frame = index * segment_frames
        if index < 0 or self.frame >= total:
            raise ValueError("segment index outside presentation")
        self.segment_frames = segment_frames
        self.frames = min(count * segment_frames, total - self.frame)
        self.start = self.frame / self.outfps
        self.end = min((self.frame + self.frames) / self.outfps, duration)
        if (segment_frames * self.infps / self.outfps).denominator != 1:
            raise ValueError("segment boundaries must fall on input frame boundaries")
        # Decode one lookahead so the last interpolated frame uses the actual
        # next source frame even when the client fetches segments out of order.
        self.input_frames = math.ceil(self.frames * self.infps / self.outfps) + 1
        self.audio_first = math.ceil(self.start * RATE / AAC_FRAME)
        # A very short final video segment still advertises an audio stream.
        last_start = ((self.frame + self.frames - 1) // segment_frames * segment_frames) / self.outfps
        self.audio_end = max(math.ceil(last_start * RATE / AAC_FRAME) + 1, math.ceil(self.end * RATE / AAC_FRAME))
        # Give the AAC encoder overlapping real PCM for its MDCT and reservoir.
        self.audio_preroll = min(8, self.audio_first)
        self.decode_start = max(Fraction(0), self.start - 1)
        self.read_length = self.end - self.decode_start + 1

    def head(self):
        return [self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
                "-copyts", "-start_at_zero"]

    def file_input(self):
        return ["-protocol_whitelist", "file", "-ss", seconds(self.decode_start),
                "-t", seconds(self.read_length), *(demux_format(self.source) if self.mode in MAIN10 else []), "-i", str(self.source)]

    def decoder(self, codec=None, coded_size=None):
        # FFmpeg seeks to a preceding keyframe and accurately decodes forward.
        # Keep the container-relative timeline until fps chooses the first
        # frame on the common CFR grid. Repeat the last decoded frame at EOF.
        matrix = "bt709" if self.mode in ("sdr8", "sdr10") else "bt2020"
        input_color = (f"in_color_matrix={matrix}:in_range=tv:in_chroma_loc={self.location}:"
                       f"out_chroma_loc={self.location}:") if self.mode in MAIN10 else ""
        filters = ["hwdownload", f"format={self.pix_fmt}",
                   f"fps=fps={fraction_text(self.infps)}:start_time={seconds(self.start)}",
                   f"tpad=stop_mode=clone:stop={self.input_frames}",
                   f"trim=end_frame={self.input_frames}"]
        if self.mode in CONVERSIONS:
            resize = (self.width, self.height) if coded_size != (self.width, self.height) else ()
            filters.extend(conversion_filters(self.mode, self.location, *resize))
        elif self.mode == "sdr8" or coded_size != (self.width, self.height):
            # Square-pixel 10-bit input is already the desired matrix, range and
            # size. Only anamorphic input needs a resample before the enhancer.
            filters.append(f"scale={self.width}:{self.height}:{input_color}out_color_matrix={matrix}:out_range=tv")
        filters.append("setsar=1")
        if self.mode not in CONVERSIONS:
            filters.append(f"format={self.pix_fmt}")
        # The bundled FFmpeg defaults to libdav1d for AV1. Select its native
        # AV1 decoder explicitly to negotiate the VideoToolbox hardware frames.
        decoder = [f"-c:{self.video}", codec] if codec else []
        return (self.head() + decoder + ["-noautorotate", "-hwaccel", "videotoolbox",
                "-hwaccel_output_format", "videotoolbox_vld"] + self.file_input() +
                ["-map", f"0:{self.video}", "-vf", ",".join(filters),
                 "-fps_mode", "passthrough", "-threads:v", "1", "-f", "rawvideo", "pipe:1"])

    def enhancer(self, metadata=None, compress=False):
        cmd = [self.native, "--width", str(self.width), "--height", str(self.height),
                "--out-width", str(self.out_width), "--out-height", str(self.out_height),
                "--in-fps", fraction_text(self.infps), "--out-fps", fraction_text(self.outfps),
                "--max-output-frames", str(self.frames)]
        if self.mode in MAIN10:
            cmd += ["--video-mode", self.output_mode, "--chroma-location", self.location]
        if compress:
            cmd += ["--hevc-bitrate", str(self.bitrate), "--keyint", str(self.segment_frames)]
            if metadata:
                cmd += ["--hdr-sei-hex", sei_nal(metadata).hex()]
        return cmd

    def hevc_vui(self):
        _, _, _, prim, trc, matrix = COLOR[self.output_mode]
        # Some VT configurations emit a Dolby Vision RPU for newly encoded
        # HLG frames. The negotiated representation carries only its HLG base.
        return (f"hevc_metadata=colour_primaries={prim}:transfer_characteristics={trc}:"
                f"matrix_coefficients={matrix}:video_full_range_flag=0:chroma_sample_loc_type={SITING[self.location]}:"
                "level=4.1:remove_dovi=1")

    def encoder(self, output, count=1, copy_video=False):
        fps = fraction_text(self.outfps)
        cmd = self.head() + ["-y", "-thread_queue_size", "2"]
        if copy_video:
            # Annex B has no per-packet timestamps. Set them at INPUT so
            # FFmpeg schedules audio and video together as each frame arrives.
            # An output-only setts delays the audio until the entire batch ends.
            ts = f"round((N+{self.frame})*{self.outfps.denominator}/({self.outfps.numerator}*TB))"
            cmd += ["-f", "hevc", "-probesize", "4096", "-analyzeduration", "1", "-framerate", fps,
                    "-bsf:v", "setts=ts=" + ts]
        else:
            if self.mode != "sdr8":
                raise ValueError("Main10 output requires the native hardware encoder")
            # The decoder normalizes NV12 to limited-range BT.709. The raw pipe
            # carries no color metadata, so describe its matrix before FFmpeg reads it.
            cmd += ["-f", "rawvideo", "-probesize", "32", "-analyzeduration", "1", "-pix_fmt", self.pix_fmt,
                    "-video_size", f"{self.out_width}x{self.out_height}", "-framerate", fps,
                    "-colorspace", "bt709", "-color_range", "tv"]
        cmd += ["-i", "pipe:0"]
        if self.has_audio():
            cmd += self.file_input()
        cmd += ["-map", "0:v:0"]
        if copy_video:
            cmd += ["-c:v", "copy", "-bsf:v", self.hevc_vui()]
        else:
            cmd += ["-vf", f"select=lt(n\\,{self.frames}),setpts=N+{self.frame},setsar=1", "-fps_mode:v", "passthrough",
                    "-c:v", "h264_videotoolbox", "-profile:v", "high", "-level:v", "4.2", "-colorspace", "bt709",
                    "-allow_sw", "0", "-realtime", "1", "-bf", "0", "-g", str(min(self.frames, self.segment_frames)),
                    "-b:v", str(self.bitrate), "-maxrate", str(self.bitrate), "-bufsize", str(self.bitrate * 2),
                    "-color_range", "tv"]
        if self.has_audio():
            pre = self.audio_first - self.audio_preroll
            samples = (self.audio_end - pre) * AAC_FRAME
            # Correct stream start offsets and discontinuities before clipping
            # on an absolute 48 kHz sample grid. Re-prime every AAC encoder,
            # then discard priming/preroll packets before MPEG-TS muxing.
            # Express PTS directly in samples: a divide/multiply through
            # floating-point seconds can truncate an exact sample boundary.
            filters = (f"aresample={RATE},aresample={RATE}:async=1:first_pts={pre*AAC_FRAME},"
                       f"atrim=end_sample={samples},apad=whole_len={samples},"
                       f"asettb=1/{RATE},asetpts=N+{pre*AAC_FRAME}")
            cmd += ["-map", f"1:{self.audio}", "-af", filters, "-c:a", "aac",
                    "-profile:a", "aac_low", "-ar", str(RATE), "-ac", "2", "-b:a", "192k",
                    "-bsf:a", f"noise=drop=lt(n\\,{self.audio_preroll+1})"]
        cmd += ["-map_metadata", "-1", "-avoid_negative_ts", "disabled", "-muxdelay", "0", "-muxpreload", "0"]
        if count == 1:
            return cmd + ["-mpegts_copyts", "1", "-mpegts_flags", "+initial_discontinuity", "-f", "mpegts", str(output)]
        # Frame numbers are local to this encoder even on an absolute-PTS seek.
        # A keyframe at every advertised boundary makes every TS independently decodable.
        boundaries = ",".join(str(i * self.segment_frames) for i in range(1, count))
        if not copy_video:
            cmd += ["-force_key_frames", f"expr:eq(mod(n,{self.segment_frames}),0)"]
        return cmd + ["-f", "segment", "-segment_frames", boundaries, "-reference_stream", "v:0",
                      "-segment_format", "mpegts",
                      "-segment_format_options", "mpegts_copyts=1:mpegts_flags=+initial_discontinuity",
                      str(output)]

    def has_audio(self):
        return self.audio is not None and self.audio_end > self.audio_first


class Pipeline:
    """Track all children and clean up on error, termination, or parent exit."""
    def __init__(self):
        self.children = []
        self.parent = os.getppid()
        self.diagnostics = {}
        self.exited = threading.Event()

    def start(self, stage, command, **kwargs):
        proc = subprocess.Popen(command, stderr=subprocess.PIPE, **kwargs)
        self.children.append((stage, proc))
        tail = bytearray()
        reader = threading.Thread(target=self.drain, args=(proc, tail), daemon=True)
        self.diagnostics[proc] = tail, reader
        reader.start()
        return proc

    def drain(self, proc, tail):
        with proc.stderr as stream:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                tail.extend(chunk)
                del tail[:-8192]
        proc.wait()
        self.exited.set()

    def failure(self, stage, proc):
        tail, reader = self.diagnostics[proc]
        reader.join(timeout=0.2)
        # FFmpeg diagnostics may echo the private media name or untrusted
        # metadata. Return only known, path-free diagnostic categories.
        diagnostic = bytes(tail).lower()
        reasons = ((b"permission denied", "permission denied"),
                   (b"operation not permitted", "operation not permitted"),
                   (b"invalid data found", "invalid input data"),
                   (b"does not support", "unsupported hardware configuration"),
                   (b"cannot allocate", "buffer allocation failed"),
                   (b"failed to create", "pipeline initialization failed"),
                   (b"broken pipe", "pipeline closed"))
        reason = next((value for match, value in reasons if match in diagnostic), "")
        suffix = f" ({reason})" if reason else ""
        return RuntimeError(f"{stage} exited with status {proc.returncode}{suffix}")

    def wait(self, until=None, poll_seconds=0.03):
        while True:
            self.exited.clear()
            if cancelled:
                raise InterruptedError("segment cancelled")
            if os.getppid() != self.parent:
                raise RuntimeError("parent exited")
            for stage, proc in self.children:
                if proc.poll() not in (None, 0):
                    raise self.failure(stage, proc)
            if (until and until()) or all(proc.returncode is not None for _, proc in self.children):
                return
            self.exited.wait(poll_seconds)

    def close(self):
        for _, proc in self.children:
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + 1
        for _, proc in self.children:
            try:
                proc.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for _, reader in self.diagnostics.values():
            reader.join(timeout=0.2)


def pts_matches(actual, expected):
    # MPEG-TS serializes a wrapping 33-bit timestamp. ffprobe may expose the
    # signed epoch when seeking directly into a long presentation.
    delta = (actual - expected + PTS_WRAP // 2) % PTS_WRAP - PTS_WRAP // 2
    return abs(delta) <= 1


def verify(window, path, pipeline, metadata=None):
    packet_fields = "packet=stream_index,pts,flags"
    if window.mode in MAIN10:
        # Decode the random-access pictures and inspect every encoded packet
        # during the same demux pass. Inter pictures need no pixel decode to
        # verify their timestamps. ffprobe interleaves packet/frame records.
        args = ["-threads", "1", "-skip_frame", "nokey", "-show_frames", "-show_streams", "-show_packets",
                "-show_entries", color_probe_fields() + ":frame=stream_index,pts:" + packet_fields, "-f", "mpegts", str(path)]
        result = probe_json(window.probe, args, pipeline)
        records = result["packets_and_frames"]
        video_probe = {"streams": [stream for stream in result["streams"] if stream.get("index") == 0],
                       "frames": [frame for frame in records if frame["type"] == "frame" and frame.get("stream_index") == 0]}
        stream, actual = checked_color(video_probe, window.output_mode)
        if (stream.get("codec_name") != "hevc" or stream.get("profile") != "Main 10"
                or stream.get("level") != 123 or stream.get("chroma_location") != window.location or actual != metadata):
            raise ValueError("encoded profile or static HDR metadata mismatch")
        if not pts_matches(video_probe["frames"][0]["pts"], window.frame * CLOCK / window.outfps):
            raise ValueError("first video frame did not decode at its advertised timestamp")
        data = [packet for packet in records if packet["type"] == "packet"]
    else:
        data = probe_json(window.probe, ["-nofind_stream_info", "-show_packets", "-show_entries", packet_fields,
                          "-f", "mpegts", str(path)], pipeline)["packets"]
    video = [p for p in data if p["stream_index"] == 0]
    audio = [p for p in data if p["stream_index"] == 1]
    if len(video) != window.frames or "K" not in video[0]["flags"]:
        raise ValueError(f"incomplete or non-keyframe video segment ({len(video)}/{window.frames} frames)")
    for i, packet in enumerate(video):
        expected = (window.frame + i) * CLOCK / window.outfps
        if not pts_matches(packet["pts"], expected):
            raise ValueError(f"video timestamp mismatch at frame {i}")
    blocks = window.audio_end - window.audio_first if window.has_audio() else 0
    if len(audio) != blocks:
        raise ValueError(f"incomplete audio segment ({len(audio)}/{blocks} AAC frames)")
    for i, packet in enumerate(audio):
        expected = (window.audio_first + i) * AAC_FRAME * CLOCK // RATE
        if not pts_matches(packet["pts"], expected):
            raise ValueError(f"audio timestamp mismatch at block {i}")


def render(spec, index, count, output, notify=False):
    batch = Window(spec, index, count)
    count = (batch.frames + batch.segment_frames - 1) // batch.segment_frames
    pipeline = Pipeline()
    with tempfile.TemporaryDirectory(prefix="." + output.name + "-", suffix=".part", dir=output.parent) as folder:
        stage = Path(folder)
        try:
            metadata = None
            codec = coded_size = source_probe = None
            if batch.mode in MAIN10:
                # Read origin, coded size and the first picture's HDR metadata
                # together at startup. For seeks, resolve the actual origin
                # first: some raw inputs lack a start timestamp and TS can begin
                # hours into the 90 kHz clock.
                if batch.frame:
                    header = probe_json(batch.probe, ["-show_entries", "format=start_time", *demux_format(batch.source),
                                        str(batch.source)], pipeline)
                    origin = Fraction(header["format"].get("start_time", "0"))
                    begin = origin + batch.decode_start
                    info, metadata = inspect_color(batch.probe, batch.source, batch.video, batch.mode, pipeline,
                                                   f"{seconds(begin)}%+#4")
                else:
                    args = color_probe_args(batch.source, batch.video, "%+#4", include_start=True)
                    header = probe_json(batch.probe, args, pipeline)
                    info, metadata = checked_color(header, batch.mode)
                    origin = Fraction(header["format"].get("start_time", "0"))
                    begin = origin
                codec = info["codec_name"]
                coded_size = (info["width"], info["height"])
                end = origin + batch.end + 2 / batch.infps
                # An absolute end checks the actual target window even when the
                # demuxer seeks backwards to a much earlier keyframe.
                interval = f"{seconds(begin)}%{seconds(end)}"
                batch.location = info["processing_chroma_location"]
                # Inspect encoded source frames concurrently with the GPU worker.
                # No segment is published until all checked metadata agrees.
                diagnostic_file = stage / "source-probe.json"
                with diagnostic_file.open("wb") as source_output:
                    source_probe = start_json_probe(batch.probe, color_probe_args(batch.source, batch.video, interval),
                                                    pipeline, source_output)
            decoder = pipeline.start("decoder", batch.decoder(codec, coded_size), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
            try:
                enhancer = pipeline.start("enhancer", batch.enhancer(metadata, compress=batch.mode in MAIN10), stdin=decoder.stdout, stdout=subprocess.PIPE)
            finally:
                decoder.stdout.close()
            try:
                target = stage / ("0.ts" if count == 1 else "%d.ts")
                pipeline.start("encoder", batch.encoder(target, count, copy_video=batch.mode in MAIN10), stdin=enhancer.stdout)
            finally:
                enhancer.stdout.close()
            if source_probe is not None:
                with diagnostic_file.open("rb") as source_output:
                    info, inspected_metadata = checked_color(read_json_probe(source_probe, pipeline, source_output), batch.mode)
                if info["processing_chroma_location"] != batch.location or inspected_metadata != metadata:
                    raise ValueError("source color metadata changed within the render window")
            for i in range(count):
                # The segment muxer closes the previous TS before opening the next.
                # Validate it while the encoder continues writing subsequent segments.
                if i + 1 < count:
                    following = stage / f"{i + 1}.ts"
                    pipeline.wait(following.exists, poll_seconds=0.005)
                    if not following.exists():
                        raise ValueError("encoder ended before the next segment boundary")
                else:
                    pipeline.wait()
                part = stage / f"{i}.ts"
                window = Window(spec, index + i)
                window.location = batch.location
                verify(window, part, pipeline, metadata)
                os.replace(part, output if i == 0 else output.parent / f"{index + i}.ts")
                if notify:
                    print(index + i, flush=True)
        finally:
            pipeline.close()


def pq_luma(code10):
    # Independent neutral-gray reference: ideal-black BT.1886 display EOTF,
    # 203 cd/m² SDR white, then SMPTE ST 2084 and limited-range luma coding.
    relative = ((code10 - 64) / 876) ** 2.4 * 203 / 10000
    x = relative ** (2610 / 16384)
    encoded = ((3424 / 4096 + (2413 / 128) * x) / (1 + (2392 / 128) * x)) ** (2523 / 32)
    return round(64 + 876 * encoded)


def check_capability(args):
    # Source admission tests hardware decoding on the actual file. Feed a known
    # P010 chart directly to the same enhancer, hardware encoder and TS mux as playback.
    fps, outfps = args.in_fps, args.out_fps
    if not 1 <= fps <= outfps <= 60:
        raise ValueError("invalid capability frame rates")
    segment = (outfps / fps).numerator
    if not (1 <= segment <= 60 and 2 <= args.width <= 1920 and 2 <= args.height <= 1080):
        raise ValueError("unsupported capability geometry or rates")
    with tempfile.TemporaryDirectory(prefix="metalfin-capability-") as folder:
        raw = Path(folder) / "calibration.raw"
        target = Path(folder) / "output.ts"
        levels = (64, 128, 256, 400, 500, 501, 502, 503, 504, 505, 506, 507, 640, 800, 904, 940)
        mode = args.video_mode
        eight = eight_bit_source(mode)
        converting = mode in CONVERSIONS
        if eight:
            levels = (16, 32, 64, 100, 125, 126, 127, 128, 129, 130, 131, 132, 160, 180, 200, 235)
        elif converting:
            # Sub-8-bit increments survive even after the PQ transfer. Sample
            # the darker portion where adjacent SDR input codes map farther apart.
            levels = (64, 80, 88, 92, 96, 97, 98, 99, 100, 101, 102, 103, 256, 640, 800, 940)
        expected = [level * (4 if eight else 1) for level in levels]
        colored = converting and CONVERSIONS[mode] == "pq10"
        if colored:
            expected = [pq_luma(level) for level in expected]
            # A Rec.709 (100,90,170) chromatic patch independently maps to
            # BT.2020/PQ (386,437,562), validating the primary/matrix conversion.
            expected[3] = 386
        width, height = args.width, args.height
        with raw.open("w+b") as samples:
            spec = dict(SourcePath=str(raw), VideoIndex=0, Width=width, Height=height,
                        OutputWidth=args.output_width, OutputHeight=args.output_height, VideoMode=args.video_mode,
                        InputFpsNum=fps.numerator, InputFpsDen=fps.denominator, OutputFpsNum=outfps.numerator,
                        OutputFpsDen=outfps.denominator, SegmentFrames=segment, VideoBitrate=5000000,
                        DurationTicks=int(segment / outfps * 10000000))
            window = Window(spec, 0)
            dtype, shift = ("B", 0) if eight else ("H", 6)
            neutral = (128 if eight else 512) << shift
            scale = 1 if eight else 4
            chroma = array(dtype, [neutral]) * width
            for i in range(window.input_frames):
                # Stripe centers stay fixed as the boundaries move across input frames.
                row = array(dtype, (levels[min((x + i) * len(levels) // width, len(levels) - 1)] << shift
                                    for x in range(width)))
                if colored:
                    for x in range(0, width, 2):
                        patch = (x + i) * len(levels) // width == 3
                        chroma[x] = 90 * scale << shift if patch else neutral
                        chroma[x + 1] = 170 * scale << shift if patch else neutral
                        if patch:
                            row[x] = row[x + 1] = 100 * scale << shift
                samples.write(row.tobytes() * height)
                samples.write(chroma.tobytes() * (height // 2))
            samples.seek(0)
            pipeline = Pipeline()
            try:
                enhancer_input = samples
                if converting:
                    converter = pipeline.start("color conversion", [window.ffmpeg, "-nostdin", "-v", "error",
                        "-xerror", "-f", "rawvideo", "-pix_fmt", window.pix_fmt, "-video_size", f"{width}x{height}",
                        "-i", "pipe:0", "-vf", ",".join(conversion_filters(mode, window.location)),
                        "-c:v", "rawvideo", "-threads:v", "1", "-f", "rawvideo", "pipe:1"],
                        stdin=samples, stdout=subprocess.PIPE)
                    enhancer_input = converter.stdout
                try:
                    enhancer = pipeline.start("enhancer", window.enhancer(compress=True),
                                              stdin=enhancer_input, stdout=subprocess.PIPE)
                finally:
                    if converting:
                        enhancer_input.close()
                try:
                    pipeline.start("muxer", window.encoder(target, copy_video=True),
                                   stdin=enhancer.stdout, stdout=subprocess.DEVNULL)
                finally:
                    enhancer.stdout.close()
                pipeline.wait()
                verify(window, target, pipeline, {})
            finally:
                pipeline.close()
        # Test decoded code values. A 10-bit SPS alone cannot distinguish a
        # fine gradation from an eight-bit intermediate or clipped HDR whites.
        pipeline = Pipeline()
        try:
            with tempfile.TemporaryFile() as samples:
                proc = pipeline.start("decoded precision check", [window.ffmpeg, "-nostdin", "-v", "error",
                    "-xerror", "-f", "mpegts", "-i", str(target), "-map", "0:v:0", "-frames:v", "1", "-vf", "crop=iw:2:0:ih/2",
                    "-pix_fmt", "yuv420p10le", "-c:v", "rawvideo", "-threads:v", "1", "-f", "rawvideo", "pipe:1"],
                    stdout=samples, stdin=subprocess.DEVNULL)
                pipeline.wait()
                if proc.returncode:
                    raise pipeline.failure("decoded precision check", proc)
                samples.seek(0)
                luma = array("H")
                luma.frombytes(samples.read(window.out_width * 2))
                if colored:
                    samples.seek(window.out_width * 4)
                    uv = array("H")
                    uv.frombytes(samples.read(window.out_width * 2))
                    x = 7 * window.out_width // (4 * len(levels))
                    if (len(uv) != window.out_width or abs(uv[x] - 437) > 8
                            or abs(uv[window.out_width // 2 + x] - 562) > 8):
                        raise ValueError("decoded output failed BT.709 to BT.2020 chroma reference")
            if len(luma) != window.out_width:
                raise ValueError("incomplete precision test frame")
            centers = [luma[(2 * i + 1) * window.out_width // (2 * len(levels))] for i in range(len(levels))]
            if max(abs(a - b) for a, b in zip(centers, expected)) > 8 or len(set(centers[4:12])) < 4:
                raise ValueError("decoded output lost ten-bit gradations or luminance range")
        finally:
            pipeline.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--spec", type=Path)
    mode.add_argument("--check-source", type=Path)
    mode.add_argument("--check-capability", action="store_true")
    parser.add_argument("--video-mode", choices=MAIN10)
    parser.add_argument("--video-index", type=int, default=0)
    parser.add_argument("--width", type=int)
    parser.add_argument("--height", type=int)
    parser.add_argument("--output-width", type=int)
    parser.add_argument("--output-height", type=int)
    parser.add_argument("--color-only", action="store_true")
    parser.add_argument("--position-ms", type=int, default=0)
    parser.add_argument("--in-fps", type=Fraction, default=Fraction(24))
    parser.add_argument("--out-fps", type=Fraction, default=Fraction(60))
    parser.add_argument("--index", type=int)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--notify-published", action="store_true")
    parser.add_argument("--count", type=int, choices=range(1, 5), default=1)
    args = parser.parse_args()
    try:
        os.setpgid(0, 0)
    except OSError:
        pass
    def terminate(signum, frame):
        global cancelled
        cancelled = True
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, terminate)
    try:
        if args.spec:
            if args.index is None or args.output is None:
                parser.error("--spec requires --index and --output")
            with args.spec.open() as stream:
                spec = json.load(stream)
            render(spec, args.index, args.count, args.output, notify=args.notify_published)
        else:
            if not args.video_mode:
                parser.error("inspection requires --video-mode")
            if args.check_source is not None:
                if not args.check_source.is_absolute() or not args.check_source.is_file() or args.video_index < 0:
                    parser.error("expected local file and nonnegative video index")
                pipeline = Pipeline()
                try:
                    probe = str(Path(FFMPEG).with_name("ffprobe"))
                    if args.color_only:
                        check_thumbnail_color(probe, args.check_source, args.video_index, args.video_mode, pipeline, args.position_ms)
                    else:
                        info, _ = inspect_color(probe, args.check_source, args.video_index, args.video_mode, pipeline)
                        # A hardware decode probe checks supported profiles and container extradata.
                        pixel_format = "nv12" if eight_bit_source(args.video_mode) else "p010le"
                        filters = ["hwdownload", f"format={pixel_format}"]
                        if args.video_mode in CONVERSIONS:
                            filters.extend(conversion_filters(args.video_mode, info["processing_chroma_location"]))
                        run_stage(pipeline, "source hardware decode", [FFMPEG, "-nostdin", "-hide_banner", "-v", "error",
                            "-xerror", f"-c:{args.video_index}", info["codec_name"], "-hwaccel", "videotoolbox",
                            "-hwaccel_output_format", "videotoolbox_vld", "-protocol_whitelist", "file",
                            "-i", str(args.check_source), "-map", f"0:{args.video_index}", "-frames:v", "1",
                            "-vf", ",".join(filters), "-c:v", "wrapped_avframe", "-f", "null", "-"])
                finally:
                    pipeline.close()
            else:
                if None in (args.width, args.height, args.output_width, args.output_height):
                    parser.error("--check-capability requires both input and output dimensions")
                check_capability(args)
    except (OSError, RuntimeError, ValueError, KeyError, struct.error) as exc:
        print(f"segment: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
