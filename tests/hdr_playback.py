"""Run the HDR/Main 10 integration suite against a disposable loopback Jellyfin server."""
import argparse
import array
import copy
import hashlib
import json
import platform
import re
import statistics
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from urllib.parse import urljoin

from client import Client, PROFILE
from hdr_fixtures import CASES, CB, CR, DURATION, LUMA, ffmpeg, generate, make_source, patch_width, probe
from markers import inspect_streams, measure
from playback_e2e import check_cache_bound, configure, fetch_master, fingerprints, no_auth, packets, parse_media, playstate, stopped_ticket

COLOR_KEYS = ("color_primaries", "color_transfer", "color_space", "color_range")
STATIC = ("Mastering display metadata", "Content light level metadata")


def build_info(root):
    dll, = (root / "data" / "plugins").glob("*/Jellyfin.Plugin.MetalFin.dll")
    package = dll.parent
    paths = [dll, package / "meta.json", package / "native/jellyfin-metalfin-vt", package / "worker/segment.py"]
    return {"plugin": json.loads(paths[1].read_text())["version"],
            "macos": platform.mac_ver()[0], "arch": platform.machine(),
            "sha256": {str(p.relative_to(package)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}}


def profile(range_type):
    result = copy.deepcopy(PROFILE)
    result["DirectPlayProfiles"][0]["VideoCodec"] = "hevc"
    result["TranscodingProfiles"][0]["VideoCodec"] = "hevc"
    result["CodecProfiles"] = [{"Type": "Video", "Codec": "hevc", "Conditions": [
        {"Condition": "Equals", "Property": "VideoProfile", "Value": "Main 10", "IsRequired": True},
        {"Condition": "Equals", "Property": "VideoRangeType", "Value": range_type, "IsRequired": True},
        {"Condition": "LessThanEqual", "Property": "VideoBitDepth", "Value": "10", "IsRequired": True},
    ]}]
    return result


def fallback(client, row, device):
    sources = client.playback(row["Id"], profile=device)["MediaSources"]
    assert sources and all("/MetalFin/" not in (s.get("TranscodingUrl") or "") for s in sources)
    assert any(s.get("Path") and (s.get("SupportsDirectPlay") or s.get("SupportsDirectStream") or
                                  s.get("TranscodingUrl")) for s in sources), "missing native playback route"
    return True


def metadata(info):
    frame = info["frames"][0]
    return {s["side_data_type"]: {k: v for k, v in s.items() if k != "side_data_type"}
            for s in frame.get("side_data_list", []) if s["side_data_type"] in STATIC}


def stop_playback(client, master, session, row, src):
    playstate(client, "/Stopped", session, row["Id"], src["Id"])
    cache = client.root / "cache" / "metalfin-v1"
    for _ in range(100):
        if stopped_ticket(client, master) and not list(cache.glob("*")):
            return
        time.sleep(.05)
    raise AssertionError("stopped session retained a ticket or cache")


def read_patches(path, width, in_width):
    # Decode original and interpolated frames without converting their primaries or transfer.
    scale = width / in_width
    data = ffmpeg("-i", path, "-map", "0:v:0", "-frames:v", "2", "-vf",
                  f"crop=iw:4:0:{round(32 * scale / 2) * 2}", "-pix_fmt", "yuv420p10le",
                  "-f", "rawvideo", "-", stdout=subprocess.PIPE).stdout
    values = array.array("H", data)
    assert len(values) == width * 6 * 2
    frames = []
    for n in (0, 1):
        channels = []
        for div, offset in ((1, 0), (2, width*4), (2, width*5)):
            plane = n * width*6 + offset
            medians = []
            for i in range(16):
                center = int((i + .5) * patch_width(in_width) * scale / div)
                medians.append(statistics.median(values[plane+center-4:plane+center+5]))
            channels.append(medians)
        frames.append(channels)
    return frames


def verify_pixels(source, output):
    frames = []
    for yuv in output:
        deltas = [max(abs(v-ref) for v, ref in zip(channel, expected))
                  for channel, expected in zip(yuv, source)]
        assert max(deltas) <= 8, f"decoded patch code excursion Y/Cb/Cr {deltas}"
        # Four levels in each 8-bit quantization bin. Flat patch medians avoid
        # counting transform noise, outlines or dithering as preserved precision.
        ref = source[0][4:12]
        fine = yuv[0][4:12]
        assert len(set(ref)) >= 7, f"source precision chart invalid: {ref}"
        mae = sum(abs(a - b) for a, b in zip(ref, fine)) / len(fine)
        # Compare to the nearest representable 8-bit code at each patch. The final
        # lossy encoder may merge adjacent codes, but must outperform that control
        # and reproduce more than the three possible rounded 8-bit plateaus.
        control = [4 * round(v / 4) for v in ref]
        control_mae = statistics.mean(abs(a-b) for a, b in zip(ref, control))
        assert len(set(fine)) > len(set(control)) and mae < control_mae, (ref, fine, control)
        frames.append({"max_abs_error_y_cb_cr": deltas, "luma_fine_codes": fine, "fine_mae": mae,
                       "rounded_8bit_mae": control_mae})
    return frames


def verify_clip(client, row, cache):
    source = Path(row["Path"])
    name = source.stem
    width, height, in_fps, pri, trc, matrix, range_type = CASES[name]
    fps = Fraction(60000, 1001) if "/" in in_fps else Fraction(60)
    out_width, out_height = (1280, 720) if height == 480 else (1920, 1080)
    original = probe(source)
    location = "topleft" if name == "PQTopLeft" else "left"
    assert original["streams"][0].get("chroma_location") == location
    assert [original["streams"][0][k] for k in COLOR_KEYS] == [pri, trc, matrix, "tv"]
    static = metadata(original)
    assert set(static) == (set(STATIC) if range_type == "HDR10" else set())
    if range_type == "HDR10":
        expected_xy = {"green_x": 13250, "green_y": 34500, "blue_x": 7500, "blue_y": 3000,
                       "red_x": 34000, "red_y": 16000, "white_point_x": 15635, "white_point_y": 16450}
        mastering = static[STATIC[0]]
        assert all(Fraction(mastering[k]) == Fraction(value, 50000) for k, value in expected_xy.items())
        assert Fraction(mastering["min_luminance"]) == Fraction(5, 1000)
        assert Fraction(mastering["max_luminance"]) == 1000
        assert static[STATIC[1]] == {"max_content": 1000, "max_average": 400}
    baseline = {e["expected"]: e for e in measure(source, 0, DURATION)}
    yuv = read_patches(source, width, width)[0]
    assert all(max(abs(a-b) for a, b in zip(actual, intended)) <= 2
               for actual, intended in zip(yuv, (LUMA, CB, CR))), "invalid encoded source chart"
    before = time.perf_counter()
    info = client.playback(row["Id"], profile=profile(range_type))
    negotiation = time.perf_counter() - before
    src = info["MediaSources"][0]
    assert "/MetalFin/start/" in (src.get("TranscodingUrl") or ""), f"{name} unexpectedly fell back"
    assert src["SupportsTranscoding"] and not src["SupportsDirectPlay"] and not src["SupportsDirectStream"]
    master = urljoin(client.base, src["TranscodingUrl"])
    variant = master
    session = info["PlaySessionId"]
    playstate(client, "", session, row["Id"], src["Id"])
    summary = {"fixture": name, "fps": str(fps), "source_fine_luma": yuv[0][4:12]}
    order = [*range(9), 13, 14, 4]
    try:
        playlist = fetch_master(client, src["TranscodingUrl"])
        attrs = next(line for line in playlist.splitlines() if line.startswith("#EXT-X-STREAM-INF:"))
        summary["variant"] = attrs
        assert f"RESOLUTION={out_width}x{out_height}" in attrs
        assert f"VIDEO-RANGE={dict(HDR10='PQ', HLG='HLG', SDR='SDR')[range_type]}" in attrs
        assert re.search(r'CODECS="hev1\.2\.4\.L\d+\.B0,mp4a\.40\.2"', attrs), attrs
        variant = urljoin(master, next(line for line in playlist.splitlines() if line and not line.startswith("#")))
        spans = parse_media(no_auth(client, variant).decode())
        assert abs(spans[-1][1] - DURATION) <= 1 / float(Fraction(in_fps))
        elapsed, paths, cache_sizes = [], {}, []
        for index in order:
            start = time.perf_counter()
            if index == 13 or (index == 4 and len(elapsed) > 9):
                assert not list(cache.glob(f"*/{index}.ts")), f"seek hit cache at segment {index}"
                playstate(client, "/Progress", session, row["Id"], src["Id"], spans[index][0])
            uri = urljoin(variant, spans[index][2])
            data = no_auth(client, uri)
            received = time.perf_counter()
            elapsed.append((received - start, received - before))
            p = client.root / "segments" / f"{name}-{index}.ts"
            p.write_bytes(data)
            paths[index] = p
            check_cache_bound(cache)
            cache_sizes.append(len(list(cache.glob("*/*.ts"))))
        # Exclude the first three-segment batch, include two successive complete
        # cold-generated batches. Do not spend time decoding inside the timing loop.
        summary.update(playback_info_seconds=round(negotiation, 3),
                       cold_seconds=round(elapsed[0][1], 3),
                       cold_segment_get_seconds=round(elapsed[0][0], 3),
                       sequential_seconds=[round(x[0], 3) for x in elapsed[:9]],
                       first_nine_segments_ready_seconds=round(elapsed[8][1], 3),
                       minimum_startup_buffer_seconds=round(max(0, max(
                           elapsed[i][1] - elapsed[0][1] - spans[i][0] for i in range(1, 9))), 3),
                       throughput_media_seconds_per_second=round((spans[8][1] - spans[2][1]) /
                                                                (elapsed[8][1] - elapsed[2][1]), 3),
                       cold_seek_seconds=[round(elapsed[i][0], 3) for i in (9, 11)],
                       max_cached_segments=max(cache_sizes))
        assert no_auth(client, uri) == p.read_bytes()
        previous = {}
        for index, path in paths.items():
            pts = packets(path, float(fps), *spans[index][:2])
            if index-1 in previous:
                for kind in ("audio", "video"):
                    assert abs(pts[kind]["first"] - previous[index-1][kind]["end"]) < .00003
            previous[index] = pts
        samples = []
        for index in (0, 4, 13, 14):
            path = paths[index]
            output = probe(path)
            v = output["streams"][0]
            assert (v["codec_name"], v["profile"], v["pix_fmt"], v["width"], v["height"]) == (
                "hevc", "Main 10", "yuv420p10le", out_width, out_height), v
            assert Fraction(v["avg_frame_rate"]) == fps
            assert [a["codec_name"] for a in inspect_streams(path) if a["codec_type"] == "audio"] == ["aac"]
            assert f".L{v['level']}." in attrs, (v["level"], attrs)
            assert [v[k] for k in COLOR_KEYS] == [pri, trc, matrix, "tv"]
            assert v.get("chroma_location") == location, (v.get("chroma_location"), location)
            assert not any("DOVI" in s["side_data_type"] or "HDR10+" in s["side_data_type"]
                           for obj in [v, *output["frames"]] for s in obj.get("side_data_list", []))
            assert metadata(output) == static, (name, index, metadata(output), static)
            pixels = verify_pixels(yuv, read_patches(path, out_width, width))
            events = measure(path, *spans[index][:2])
            assert events, f"no A/V marker at {name} segment {index}"
            for e in events:
                ref = baseline[e["expected"]]
                assert abs(e["av_ms"]) <= 65 and abs(e["video"]-ref["video"]) <= .050
                assert abs(e["audio"]-ref["audio"]) <= .015
            samples.append({"segment": index, "color": [v[k] for k in COLOR_KEYS],
                            "profile": v["profile"], "chroma_location": location, "static_metadata": metadata(output),
                            "packets": previous[index], "patches": pixels, "av_ms": [e["av_ms"] for e in events],
                            "events": events})
        summary["sampled_segments"] = samples
    finally:
        stop_playback(client, variant, session, row, src)
    summary["stopped_and_clean"] = True
    return summary


def sustained_trial(client, row, mode):
    # No output probing, disk writes, progress reporting or sleeps in the measured
    # loop. Every response body must arrive before the next segment is requested.
    before = time.perf_counter()
    info = client.playback(row["Id"], profile=profile(mode))
    src = info["MediaSources"][0]
    assert "/MetalFin/start/" in (src.get("TranscodingUrl") or "")
    master = urljoin(client.base, src["TranscodingUrl"])
    variant = master
    session = info["PlaySessionId"]
    playstate(client, "", session, row["Id"], src["Id"])
    try:
        playlist = fetch_master(client, src["TranscodingUrl"])
        variant = urljoin(master, next(line for line in playlist.splitlines() if line and not line.startswith("#")))
        spans = parse_media(no_auth(client, variant).decode())
        assert len(spans) >= 36
        arrivals = []
        for _, _, uri in spans[:36]:
            chunk = no_auth(client, urljoin(variant, uri))
            arrivals.append(time.perf_counter() - before)
            assert len(chunk) >= 188 and chunk[0] == 0x47
        batches = []
        for i in range(3, 36, 3):
            batches.append(round((spans[i+2][1] - spans[i][0]) / (arrivals[i+2] - arrivals[i-1]), 3))
        worst_rolling = min((spans[i+2][1] - spans[i][0]) / (arrivals[i+2] - arrivals[i-1])
                            for i in range(3, 34))
        return {"fixture": Path(row["Path"]).stem, "segments": 36, "cold_seconds": round(arrivals[0], 3),
                "media_seconds": round(spans[35][1], 3), "wall_seconds": round(arrivals[-1], 3),
                "warm_media_seconds_per_second": round((spans[35][1] - spans[2][1]) /
                                                       (arrivals[-1] - arrivals[2]), 3),
                "three_segment_batch_rates": batches, "worst_rolling_three_segments_rate": round(worst_rolling, 3),
                "required_extra_startup_buffer_seconds": round(max(0, max(arrivals[i] - arrivals[0] -
                        spans[i][0] for i in range(1, 36))), 3),
                "segment_arrival_seconds": [round(t, 3) for t in arrivals]}
    finally:
        stop_playback(client, variant, session, row, src)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=18641)
    parser.add_argument("--fixtures-only", action="store_true")
    parser.add_argument("--sustained", action="store_true", help="time 36 contiguous 1080p segments per HDR mode")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    client = Client(args.root, args.port)
    if args.fixtures_only and not args.sustained:
        generate(client.root)
        return
    if args.sustained:
        names = {"PQ10Long": "HDR10", "HLG10Long": "HLG"}
        media = client.root / "media"
        if args.fixtures_only or any(not (media / (name + ".mp4")).exists() for name in names):
            for name in names:
                width, height, _, *color = CASES[name.removesuffix("Long")]
                make_source(media, name, (width, height, "30000/1001", *color), duration=47)
        if args.fixtures_only:
            return
        rows = client.setup(tuple(names))
        configure(client)
        results = []
        for row in rows:
            results.append(sustained_trial(client, row, names[Path(row["Path"]).stem]))
            report = {"build": build_info(client.root), "clips": results}
            (args.output or client.root / "sustained.json").write_text(json.dumps(report, indent=2) + "\n")
            print(row["Name"], results[-1]["warm_media_seconds_per_second"], flush=True)
        return
    output = args.output or client.root / "hdr-results.json"
    rows = {Path(r["Path"]).stem: r for r in client.setup((*CASES, "DvSignal", "Plus10"))}
    initial = fingerprints(client.root / "media")
    configure(client)
    main10 = profile("HDR10")
    missing_range = copy.deepcopy(main10)
    missing_range["CodecProfiles"][0]["Conditions"].pop(1)
    missing_main10 = copy.deepcopy(main10)
    missing_main10["CodecProfiles"][0]["Conditions"].pop(0)
    mp4_only = copy.deepcopy(main10)
    mp4_only["TranscodingProfiles"][0]["Container"] = "mp4"
    no_evidence = copy.deepcopy(main10)
    no_evidence["CodecProfiles"] = []
    negatives = {}
    for label, name, device in (("DOVI", "DvSignal", main10), ("HDR10Plus", "Plus10", main10),
                                ("missing_range", "PQ10", missing_range),
                                ("missing_main10", "PQ10", missing_main10),
                                ("mp4_only", "PQ10", mp4_only), ("AVC_only", "PQ10", PROFILE),
                                ("broad_unverified_HEVC", "PQ10", no_evidence), ("wrong_range", "HLG10", main10)):
        negatives[label] = fallback(client, rows[name], device)
    report = {"build": build_info(client.root), "fallback": negatives, "clips": []}
    output.write_text(json.dumps(report, indent=2) + "\n")
    for name in CASES:
        row = verify_clip(client, rows[name], client.root / "cache" / "metalfin-v1")
        report["clips"].append(row)
        output.write_text(json.dumps(report, indent=2) + "\n")
        print({k: row[k] for k in ("fixture", "cold_seconds", "cold_seek_seconds",
                                    "throughput_media_seconds_per_second")}, flush=True)
    assert initial == fingerprints(client.root / "media"), "fixture changed during playback"
    report["source_files_unchanged"] = True
    output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
