"""Compare independent HLS samples from isolated releases at matching media positions."""
import argparse
import array
import json
import subprocess
from pathlib import Path

from markers import BIN


def packet_timestamp_lists(path):
    cmd = [str(BIN / "ffprobe"), "-v", "error", "-show_packets", "-show_entries",
           "packet=stream_index,pts,dts,duration,flags", "-of", "json", str(path)]
    packets = json.loads(subprocess.check_output(cmd))["packets"]
    return {kind: [(p["pts"], p["dts"], p["duration"], p["flags"]) for p in packets
                   if p["stream_index"] == index] for index, kind in enumerate(("video", "audio"))}


def decoded(path, args):
    cmd = [str(BIN / "ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin",
           "-threads", "2", "-hwaccel", "none", "-copyts", "-i", str(path)]
    return subprocess.check_output(cmd + args + ["pipe:1"])


def video_frame_hashes(path):
    output = decoded(path, ["-map", "0:v:0", "-an", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough",
                           "-threads", "1", "-c:v", "rawvideo", "-f", "framehash", "-hash", "sha256"])
    return [row.split(",")[-1].strip() for row in output.decode().splitlines() if not row.startswith("#")]


def small_pixels(path):
    return decoded(path, ["-map", "0:v:0", "-an", "-vf", "scale=128:72:flags=area,format=yuv420p",
                         "-fps_mode", "passthrough", "-threads", "1", "-f", "rawvideo"])


def pcm(path):
    return decoded(path, ["-map", "0:a:0", "-vn", "-c:a", "pcm_s16le", "-f", "s16le"])


def evaluate(baseline, candidate):
    before = packet_timestamp_lists(baseline)
    after = packet_timestamp_lists(candidate)
    assert before == after, f"{baseline.name}: differing packet PTS, DTS, duration, or flags"
    previous_frames, current_frames = video_frame_hashes(baseline), video_frame_hashes(candidate)
    assert len(previous_frames) == len(current_frames) == len(before["video"])
    baseline_pcm, current_pcm = pcm(baseline), pcm(candidate)
    assert len(baseline_pcm) == len(current_pcm)
    changed = sum(a != b for a, b in zip(previous_frames, current_frames))
    result = {
        "sample": baseline.stem, "byte_identical_transport": baseline.read_bytes() == candidate.read_bytes(),
        "identical_integer_packet_timestamps_and_flags": True, "video_packets": len(before["video"]),
        "audio_packets": len(before["audio"]), "identical_full_resolution_frames": len(current_frames) - changed,
        "full_resolution_frames": len(current_frames), "decoded_pcm_bytes": len(baseline_pcm),
        "identical_decoded_s16_pcm": baseline_pcm == current_pcm,
    }
    if changed:
        left, right = small_pixels(baseline), small_pixels(candidate)
        assert len(left) == len(right)
        deltas = bytes(abs(a - b) for a, b in zip(left, right))
        result["downsampled_128x72_yuv"] = {"samples": len(deltas), "max_abs_delta_8bit": max(deltas),
                "mean_abs_delta_8bit": round(sum(deltas) / len(deltas), 5)}
    if baseline_pcm != current_pcm:
        left, right = array.array("h", baseline_pcm), array.array("h", current_pcm)
        result["max_abs_sample_delta_s16"] = max(abs(a - b) for a, b in zip(left, right))
    return result


def main():
    p = argparse.ArgumentParser()
    p.add_argument("baseline", type=Path)
    p.add_argument("candidate", type=Path)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    rows = []
    for path in sorted(args.baseline.glob("Clock*.ts")):
        other = args.candidate / path.name
        if other.is_file():
            rows.append(evaluate(path, other))
    for name in ("Clock480", "Clock720"):
        assert all(any(row["sample"] == f"{name}-{i}" for row in rows) for i in (0, 1, 2, 3))
    evidence = {"method": "Software-decoded full-resolution yuv420p SHA-256 per frame and full stereo PCM; integer MPEG-TS packet timestamps, durations and flags grouped by stream.", "samples": rows}
    args.output.write_text(json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main()
