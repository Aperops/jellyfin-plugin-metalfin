"""Compare cold HLS requests at the same media positions on isolated Jellyfin builds."""
import argparse
import json
import time
from pathlib import Path
from urllib.parse import urljoin

from client import Client
from playback_e2e import configure, fetch_master, no_auth, parse_media, playstate
from markers import DURATION


def trial(client, item, seconds):
    start = time.perf_counter()
    info = client.playback(item["Id"])
    source = info["MediaSources"][0]
    master = urljoin(client.base, source["TranscodingUrl"])
    assert "/MetalFin/" in master
    session = info["PlaySessionId"]
    playstate(client, "", session, item["Id"], source["Id"])
    try:
        playlist = fetch_master(client, source["TranscodingUrl"])
        variant = urljoin(master, next(line for line in playlist.splitlines() if line and line[0] != "#"))
        spans = parse_media(no_auth(client, variant).decode())
        requests = []
        for left, right, uri in spans:
            before = time.perf_counter()
            data = no_auth(client, urljoin(variant, uri))
            now = time.perf_counter()
            assert data and data[0] == 0x47
            requests.append({"media_end": round(right, 5), "request": round(now - before, 4),
                             "elapsed": round(now - start, 4)})
            if right >= seconds:
                break
        seeks = []
        for target in (49.2, 24.2):
            index = next(i for i, (left, right, uri) in enumerate(spans) if left <= target < right)
            before = time.perf_counter()
            playstate(client, "/Progress", session, item["Id"], source["Id"], target)
            no_auth(client, urljoin(variant, spans[index][2]))
            seeks.append(round(time.perf_counter() - before, 4))
        return {"fixture": item["Name"], "startup": requests[0]["elapsed"], "seek": seeks,
                "four_seconds_ready": next(r["elapsed"] for r in requests if r["media_end"] >= 4),
                "sequential": requests}
    finally:
        playstate(client, "/Stopped", session, item["Id"], source["Id"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--seconds", type=int, choices=range(4, DURATION + 1), default=8)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    client = Client(args.root, args.port)
    items = sorted(client.setup(), key=lambda i: i["Name"])
    configure(client)
    client.capabilities()
    results = []
    for run in range(args.runs):
        for item in items if run % 2 == 0 else reversed(items):
            row = trial(client, item, args.seconds)
            results.append(row)
            print(row["fixture"], row["startup"], row["seek"], row["four_seconds_ready"], flush=True)
            args.output.write_text(json.dumps(results, indent=2) + "\n")
