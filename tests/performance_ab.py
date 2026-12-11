"""Counterbalanced HTTP performance trials on disposable Jellyfin instances and identical source bytes."""
import argparse
import hashlib
import json
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin

from client import Client, PROFILE
from hdr_playback import build_info, profile, stop_playback
from playback_e2e import configure, fetch_master, no_auth, parse_media, playstate

MODES = {"Clock480": None, "Clock720": None, "Grey10Long": "SDR",
         "PQ10Long": "HDR10", "HLG10Long": "HLG"}
METRICS = ("playback_info_s", "first_get_s", "first_segment_s", "two_segments_s", "three_segments_s",
           "four_segments_s", "forward_seek_s",
           "backward_seek_s", "warm_media_per_wall", "worst_rolling_3_rate", "extra_buffer_s")


def trial(client, row, count):
    mode = MODES[Path(row["Path"]).stem]
    before = time.perf_counter()
    info = client.playback(row["Id"], profile=profile(mode) if mode else PROFILE)
    negotiated = time.perf_counter()
    source = info["MediaSources"][0]
    assert "/MetalFin/" in (source.get("TranscodingUrl") or ""), "requested source fell back"
    master = urljoin(client.base, source["TranscodingUrl"])
    variant = master
    session = info["PlaySessionId"]
    playstate(client, "", session, row["Id"], source["Id"])
    try:
        master_playlist = fetch_master(client, source["TranscodingUrl"])
        selected = next(s for s in master_playlist.splitlines() if s and not s.startswith("#"))
        variant = urljoin(master, selected)
        spans = parse_media(no_auth(client, variant).decode())
        assert len(spans) > max(count+2, 40)
        arrivals = []
        total_bytes = 0
        first_get = time.perf_counter()
        for _, _, uri in spans[:count]:
            data = no_auth(client, urljoin(variant, uri))
            arrivals.append(time.perf_counter() - before)
            assert len(data) >= 188 and data[0] == 0x47
            total_bytes += len(data)
        rate = (spans[count-1][1] - spans[2][1]) / (arrivals[-1] - arrivals[2])
        floor = min((spans[i+2][1] - spans[i][0]) / (arrivals[i+2] - arrivals[i-1])
                    for i in range(3, count-2))
        buffer = max(0, max(arrivals[i] - arrivals[0] - spans[i][0] for i in range(1, count)))
        seeks = []
        for pos in (40.2, 19.2):
            index = next(i for i, (lo, hi, _) in enumerate(spans) if lo <= pos < hi)
            assert not list((client.root / "cache/metalfin-v1").glob(f"*/{index}.ts")), "expected cold seek"
            start = time.perf_counter()
            playstate(client, "/Progress", session, row["Id"], source["Id"], pos)
            data = no_auth(client, urljoin(variant, spans[index][2]))
            seeks.append(time.perf_counter() - start)
            assert len(data) >= 188 and data[0] == 0x47
        values = (negotiated-before, arrivals[0]-(first_get-before), *arrivals[:4],
                  *seeks, rate, floor, buffer)
        result = {k: round(v, 4) for k, v in zip(METRICS, values)}
        result.update(bytes=total_bytes, segment_seconds=round(spans[0][1], 4),
                      arrivals_s=[round(t, 4) for t in arrivals])
        return result
    finally:
        stop_playback(client, variant, session, row, source)


def summarize(trials):
    summary = {}
    for fixture in sorted({t["fixture"] for t in trials}):
        for build in sorted({t["build"] for t in trials}):
            selected = [t for t in trials if t["fixture"] == fixture and t["build"] == build]
            if selected:
                summary.setdefault(fixture, {})[build] = {metric: round(statistics.median(
                    t[metric] for t in selected), 4) for metric in METRICS}
    return summary


def paired_changes(trials, labels):
    baseline, candidate = labels
    changes = {}
    for name in sorted({t["fixture"] for t in trials}):
        pairs = {}
        for trial_result in trials:
            if trial_result["fixture"] == name:
                pairs.setdefault(trial_result["round"], {})[trial_result["build"]] = trial_result
        complete = [pair for pair in pairs.values() if baseline in pair and candidate in pair]
        result = {}
        for metric in METRICS:
            ratios = [100 * (pair[candidate][metric] / pair[baseline][metric] - 1)
                      for pair in complete if pair[baseline][metric] > 0]
            if ratios:
                result[metric] = {"median": round(statistics.median(ratios), 2),
                                  "min": round(min(ratios), 2), "max": round(max(ratios), 2)}
        changes[name] = result
    return changes


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--server", action="append", nargs=3, required=True, metavar=("LABEL", "ROOT", "PORT"))
    p.add_argument("--rounds", type=int, choices=range(1, 10), default=3)
    p.add_argument("--warm-profiles", action="store_true",
                   help="resolve each device/source profile before comparing cold per-session segments")
    p.add_argument("--segments", type=int, choices=range(6, 37), default=12)
    p.add_argument("--fixtures", nargs="+", choices=MODES, default=list(MODES))
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    clients, libraries, source_hashes, builds = {}, {}, {}, {}
    for label, root, port in args.server:
        assert label not in clients, "duplicate server label"
        client = Client(root, int(port))
        rows = client.setup(tuple(args.fixtures))
        configure(client)
        libraries[label] = {Path(row["Path"]).stem: row for row in rows}
        hashes = {name: hashlib.sha256(Path(row["Path"]).read_bytes()).hexdigest()
                  for name, row in libraries[label].items()}
        assert not source_hashes or hashes == source_hashes, "fixture hashes differ across builds"
        source_hashes = hashes
        clients[label] = client
        builds[label] = build_info(client.root)
    report = {"started_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "builds": builds, "fixture_sha256": source_hashes, "segments": args.segments,
              "rounds": args.rounds, "seek_seconds": [40.2, 19.2], "trials": [],
              "profile_cache_warmed_before_timing": args.warm_profiles}
    if args.warm_profiles:
        for label, client in clients.items():
            for name, row in libraries[label].items():
                mode = MODES[name]
                info = client.playback(row["Id"], profile=profile(mode) if mode else PROFILE)
                src = info["MediaSources"][0]
                assert "/MetalFin/" in (src.get("TranscodingUrl") or "")
                playstate(client, "", info["PlaySessionId"], row["Id"], src["Id"])
                target_url = urljoin(client.base, src["TranscodingUrl"])
                if "/MetalFin/start/" in src["TranscodingUrl"]:
                    pl = fetch_master(client, src["TranscodingUrl"])
                    target_url = urljoin(target_url, next(s for s in pl.splitlines() if s and not s.startswith("#")))
                stop_playback(client, target_url, info["PlaySessionId"], row, src)
    for iteration in range(args.rounds):
        fixtures = list(args.fixtures if iteration % 2 == 0 else reversed(args.fixtures))
        for name in fixtures:
            pos = args.fixtures.index(name)
            pair = list(clients)
            if (iteration + pos) % 2:
                pair.reverse()
            for label in pair:
                result = trial(clients[label], libraries[label][name], args.segments)
                result.update(fixture=name, build=label, round=iteration+1)
                report["trials"].append(result)
                report["median"] = summarize(report["trials"])
                args.output.write_text(json.dumps(report, indent=2)+"\n")
                print(label, name, iteration+1, result["first_segment_s"], result["forward_seek_s"],
                      result["warm_media_per_wall"], flush=True)
    report["finished_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if len(clients) == 2:
        report["paired_percent_change"] = paired_changes(report["trials"], list(clients))
    args.output.write_text(json.dumps(report, indent=2)+"\n")


if __name__ == "__main__":
    main()
