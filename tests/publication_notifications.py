"""Exercise worker stdout notifications with an isolated Jellyfin and a CPU-only test worker.

For this test only, install a copy of this file in the disposable plugin as worker/segment.py.
The normal entry point refuses to run against the real worker or a production server.
"""
import argparse
import json
import os
import select
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, IncompleteRead
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit


def wait_for(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("Expected test event did not occur")
        time.sleep(0.01)


def fake_worker():
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec")
    parser.add_argument("--index", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--notify-published", action="store_true", required=True)
    args = parser.parse_args()
    control = Path(__file__).resolve().parents[4] / "control"
    mode = (control / "mode").read_text()
    with (control / "invocations").open("a") as log:
        print(args.index, args.count, mode, file=log)

    def publish(index):
        path = args.output.parent / f"{index}.ts"
        partial = path.with_suffix(".test-part")
        partial.write_bytes(f"fake-published-{index}".encode())
        os.replace(partial, path)

    if mode == "clean-and-hold":
        publish(args.index)
        print(args.index, flush=True)
        wait_for(lambda: (control / "release").exists(), 15)
    elif mode in ("opening-success", "opening-failure"):
        assert args.index == 0 and args.count >= 2
        publish(0)
        print(0, flush=True)
        wait_for(lambda: (control / "release").exists(), 15)
        if mode == "opening-failure":
            sys.exit(7)
        publish(1)
        print(1, flush=True)
    elif mode == "silent-exit":
        print("noise\n999\n-1", flush=True)
        publish(args.index)
    elif mode == "empty-exit":
        print(args.index, flush=True)
    elif mode == "failure":
        sys.exit(7)
    elif mode in ("shared-cancel", "partial-failure"):
        wait_for(lambda: (control / "release").exists(), 15)
        publish(args.index)
        print(args.index, flush=True)
        if mode == "partial-failure":
            sys.exit(7)
    elif mode == "hang":
        time.sleep(120)
    else:
        raise ValueError("Unknown test mode")


def validate(client, item, mode):
    from playback_e2e import fetch_master, no_auth, parse_media, playstate, stopped_ticket, worker_descendants

    root = client.root
    control = root / "control"
    gate = control / "release"
    gate.unlink(missing_ok=True)
    invocations = control / "invocations"
    count_before = len(invocations.read_text().splitlines()) if invocations.exists() else 0
    (control / "mode").write_text(mode)
    obj = client.playback(item["Id"])
    source, session = obj["MediaSources"][0], obj["PlaySessionId"]
    assert source["TranscodingUrl"].startswith("/MetalFin/start/")
    master = urljoin(client.base, source["TranscodingUrl"])
    media = master
    playstate(client, "", session, item["Id"], source["Id"])
    try:
        manifest = fetch_master(client, source["TranscodingUrl"])
        media = urljoin(master, next(s for s in manifest.splitlines() if s and not s.startswith("#")))
        spans = parse_media(no_auth(client, media).decode())

        def fetch(index):
            try:
                data = no_auth(client, urljoin(media, spans[index][2]))
            except HTTPError as error:
                return error.code
            assert data == f"fake-published-{index}".encode()
            return 200

        def rendered():
            return invocations.exists() and len(invocations.read_text().splitlines()) > count_before

        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            if mode == "shared-cancel":
                target = urlsplit(urljoin(media, spans[0][2]))
                connection = HTTPConnection(target.netloc, timeout=8)
                connection.request("GET", target.path)
                try:
                    wait_for(rendered)
                    survivor = pool.submit(fetch, 0)
                    time.sleep(0.35)
                    assert not survivor.done()
                    connection.sock.shutdown(socket.SHUT_RDWR)
                finally:
                    connection.close()
                time.sleep(0.15)
                gate.touch()
                statuses = [survivor.result(timeout=8)]
            elif mode in ("opening-success", "opening-failure"):
                first = fetch(0)
                target = urlsplit(urljoin(media, spans[1][2]))
                connection = HTTPConnection(target.netloc, timeout=5)
                try:
                    connection.request("GET", target.path, headers={"Range": "bytes=0-"})
                    response = connection.getresponse()
                    assert response.status == 200 and response.chunked
                    assert not select.select([connection.sock], [], [], 0.1)[0]
                    gate.touch()
                    if mode == "opening-failure":
                        try:
                            response.read()
                        except (IncompleteRead, ConnectionResetError):
                            pass
                        else:
                            raise AssertionError("A failed opening segment completed its HTTP response")
                    else:
                        assert response.read() == b"fake-published-1"
                    statuses = [first, response.status]
                finally:
                    gate.touch()
                    connection.close()
            elif mode == "partial-failure":
                first = pool.submit(fetch, 0)
                wait_for(rendered)
                missing = pool.submit(fetch, 1)
                time.sleep(0.25)
                gate.touch()
                statuses = [first.result(timeout=8), missing.result(timeout=8)]
            else:
                future = pool.submit(fetch, 0)
                statuses = [future.result(timeout=75 if mode == "hang" else 8)]
                if mode == "clean-and-hold":
                    assert not gate.exists() and worker_descendants(int((root / "server.pid").read_text()))
                    gate.touch()
        elapsed = time.monotonic() - started
        expected = {"clean-and-hold": [200], "silent-exit": [200], "empty-exit": [503],
                    "failure": [503], "shared-cancel": [200], "partial-failure": [200, 503], "hang": [503],
                    "opening-success": [200, 200], "opening-failure": [200, 200]}
        assert statuses == expected[mode], (mode, statuses)
        if mode == "hang":
            assert 55 <= elapsed <= 72, elapsed
        count = len(invocations.read_text().splitlines()) - count_before
        assert count == 1, (mode, count)
        return {"mode": mode, "response_statuses": statuses, "worker_invocations": count,
                "elapsed_seconds": round(elapsed, 3)}
    finally:
        gate.touch()
        playstate(client, "/Stopped", session, item["Id"], source["Id"])
        cache = root / "cache/metalfin-v1"
        pid = int((root / "server.pid").read_text())
        wait_for(lambda: not any(cache.iterdir()) and stopped_ticket(client, media) and not worker_descendants(pid))


def main():
    from client import Client
    from playback_e2e import configure

    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--include-timeout", action="store_true")
    args = parser.parse_args()
    client = Client(args.root, args.port)
    matches = list((client.root / "data/plugins").glob("MetalFin_*/worker/segment.py"))
    assert len(matches) == 1 and matches[0].read_bytes() == Path(__file__).read_bytes(), "needs a dedicated fake-worker installation"
    (client.root / "control").mkdir(exist_ok=True)
    rows = client.setup()
    configure(client)
    client.capabilities()
    modes = ["clean-and-hold", "silent-exit", "empty-exit", "failure", "shared-cancel", "partial-failure",
             "opening-success", "opening-failure"]
    if args.include_timeout:
        modes.append("hang")
    import hashlib
    dll = matches[0].parents[1] / "Jellyfin.Plugin.MetalFin.dll"
    report = {"server": "Jellyfin 12.4, isolated loopback", "worker": "synthetic CPU-only publication fixture",
              "dll_sha256": hashlib.sha256(dll.read_bytes()).hexdigest(), "cases": []}
    for mode in modes:
        row = validate(client, rows[0], mode)
        row["stop_cleaned_cache_ticket_and_child_processes"] = True
        report["cases"].append(row)
        print(row, flush=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    if "--notify-published" in sys.argv:
        fake_worker()
    else:
        main()
