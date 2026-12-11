"""Exercise a running isolated Jellyfin + MetalFin via the normal simulated client flow."""
import argparse
import hashlib
import json
import shutil
import socket
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from http.client import HTTPConnection
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit

from client import Client, PLUGIN
from markers import BIN, FIXTURES, DURATION, inspect_streams, measure


def fingerprints(media):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in media.iterdir() if p.is_file()}


def native_check(source):
    assert "/MetalFin/" not in (source.get("TranscodingUrl") or ""), "unexpected enhanced route"
    assert source["SupportsDirectPlay"] and source["Path"], "native direct play lost"


def no_auth(client, url):
    if not url.startswith(client.base):
        raise ValueError("Expected an isolate HLS URL")
    with client.http.open(url, timeout=120) as r:
        return r.read()


def stopped_ticket(client, url):
    try:
        no_auth(client, url)
    except HTTPError as ex:
        return ex.code == 404
    return False


def fetch_master(client, transcoding_url):
    assert (transcoding_url or "").startswith(("/MetalFin/start/", "/MetalFin/hls/")), transcoding_url
    url = urljoin(client.base, transcoding_url)
    if "/MetalFin/start/" in transcoding_url:
        try:
            no_auth(client, url)
        except HTTPError as ex:
            assert ex.code == 401, ex.code
        else:
            raise AssertionError("Authenticated start entry accepted unauthenticated GET")
        return client.call(transcoding_url, raw=True).decode()
    return no_auth(client, url).decode()


def worker_descendants(pid):
    lines = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid=,comm="], text=True).splitlines()
    descendants, members = {pid}, []
    processes = [line.strip().split(maxsplit=2) for line in lines]
    while True:
        children = [(int(p), name) for p, parent, name in processes
                    if int(parent) in descendants and int(p) not in descendants]
        if not children:
            return members
        descendants.update(p for p, _ in children)
        members.extend(Path(name).name for _, name in children)


def playstate(client, path, session, item, source, position=0):
    client.call("/Sessions/Playing" + path, {"ItemId": item, "MediaSourceId": source,
                "PlaySessionId": session, "PlayMethod": "Transcode", "CanSeek": True,
                "PositionTicks": round(position * 1e7), "IsPaused": False})


def configure(client):
    cfg = client.call(f"/Plugins/{PLUGIN}/Configuration")
    probe_id = client.root / "probe-user-id"
    allowed_users = [client.uid] + ([probe_id.read_text()] if probe_id.is_file() else [])
    cfg.update(Enabled=True, AllowedUserIds=allowed_users, AllowedDeviceIds=[],
               ClientName="Hills", ClientVersion="")
    client.call(f"/Plugins/{PLUGIN}/Configuration", cfg)


def parse_media(text):
    spans, start, duration = [], 0.0, None
    assert "#EXT-X-ENDLIST" in text and "#EXT-X-PLAYLIST-TYPE:VOD" in text, "expected seekable VOD"
    lines = text.splitlines()
    assert "#EXT-X-INDEPENDENT-SEGMENTS" in lines
    target = int(next(line.split(":")[1] for line in lines if line.startswith("#EXT-X-TARGETDURATION:")))
    for line in lines:
        if line.startswith("#EXTINF:"):
            assert duration is None
            duration = float(line.removeprefix("#EXTINF:").split(",")[0])
            assert duration > 0 and int(duration + 0.5) <= target
        elif line and not line.startswith("#"):
            assert duration is not None
            spans.append((start, start + duration, line))
            start += duration
            duration = None
    assert spans and duration is None
    return spans


def sample_windows(spans):
    def segment_at(seconds):
        return next(i for i, (_, end, _) in enumerate(spans) if seconds < end)

    def cover(start, seconds, minimum_segments=1):
        end = start + minimum_segments
        while end < len(spans) and spans[end - 1][1] - spans[start][0] < seconds - 0.000001:
            end += 1
        return range(start, end)

    # Keep a fixed observing interval as segment duration changes. Include the
    # final segment even when it is too short to carry a complete marker.
    return (
        ("startup", cover(0, 4, minimum_segments=2)),
        ("forward_seek", cover(segment_at(43.7), 4, minimum_segments=2)),
        ("backward_seek", cover(segment_at(17.3), 4)),
        ("tail", range(segment_at(spans[-1][1] - 4), len(spans))),
    )


def packets(path, video, start, end):
    out = subprocess.check_output([str(BIN / "ffprobe"), "-v", "error", "-f", "mpegts", "-show_packets",
                       "-show_entries", "packet=stream_index,pts_time,duration_time,flags", "-of", "json", str(path)])
    rows = json.loads(out)["packets"]
    summary = {}
    for index, kind in [(0, "video"), (1, "audio")]:
        values = [p for p in rows if p["stream_index"] == index]
        pts = [float(p["pts_time"]) for p in values]
        assert pts and all(b > a for a, b in zip(pts, pts[1:])), f"{kind} timestamps do not increase"
        step = 1 / video if kind == "video" else 1024 / 48000
        assert max((abs(b - a - step) for a, b in zip(pts, pts[1:])), default=0) < 0.00003, f"{kind} packet gap"
        assert -0.00003 < pts[0] - start < (0.00003 if kind == "video" else step + 0.00003)
        assert abs(pts[-1] + step - end) < step + 0.001
        if kind == "video":
            assert len(pts) == round((end - start) * video), "wrong video frame count"
            assert "K" in values[0]["flags"], "segment not independently decodable"
        summary[kind] = {"first": pts[0], "end": round(pts[-1] + step, 6), "count": len(pts)}
    return summary


def decode_window(samples, baseline, directory):
    start = samples[0]["window"][0]
    end = samples[-1]["window"][1]
    # MPEG-TS uses presentation timestamps on a common media timeline.
    # Decode consecutive segments together to observe transitions spanning a cut.
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".ts") as joined:
        for sample in samples:
            with sample["path"].open("rb") as segment:
                shutil.copyfileobj(segment, joined)
        joined.flush()
        events = measure(Path(joined.name), start, end)
    assert len(events) >= 3, f"missing marker coverage in {start:.3f}–{end:.3f}s"
    for event in events:
        original = baseline[event["expected"]]
        for kind in ("video", "audio"):
            event[f"{kind}_delta_from_input_ms"] = round((event[kind] - original[kind]) * 1000, 2)
        assert abs(event["av_ms"]) <= 65, event
        assert abs(event["video_delta_from_input_ms"]) <= 50, event
        assert abs(event["audio_delta_from_input_ms"]) <= 15, event
        sample = next(s for s in samples if s["window"][0] <= event["expected"] < s["window"][1])
        sample["events"].append(event)
    return len(events)


def pending_job(cache, index):
    return next(cache.glob(f"*/.{index}.ts-*.part"), None)


def check_cache_bound(cache):
    assert len(list(cache.glob("*/*.ts"))) <= 3, "cache exceeded three segments for one renderer"
    assert len(list(cache.glob("*/.*.ts-*.part"))) <= 1, "more than one render job is staging"


def choose_cold_segment(spans, cache, used, recent, *other_recent):
    """Choose a fresh, distant seek rather than joining a nearby batch."""
    candidates = [i for i in range(len(spans)) if i not in used
                  and all(abs(i - anchor) > 2 for anchor in (recent, *other_recent))
                  and not next(cache.glob(f"*/{i}.ts"), None) and not pending_job(cache, i)]
    assert candidates, f"no unused segment outside the possible batch around {recent}"
    return max(candidates, key=lambda i: abs(i - recent))


def probe_received(data, directory, fps, start, end):
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".ts") as received:
        received.write(data)
        received.flush()
        packets(Path(received.name), float(fps), start, end)


def retry_aborted_segment(client, url, index, cache, fps, start, end, directory, prior_index):
    assert url.startswith(client.base)
    before = {p.name for p in cache.glob("*/*.ts")}
    assert f"{index}.ts" not in before and not pending_job(cache, index)
    target = urlsplit(url)
    connection = HTTPConnection(target.netloc, timeout=10)
    try:
        request_target = target.path + ("?" + target.query if target.query else "")
        connection.request("GET", request_target)
        for _ in range(300):
            if pending_job(cache, index):
                break
            time.sleep(0.01)
        assert pending_job(cache, index), "did not observe encoding before aborting connection"
        check_cache_bound(cache)
        connection.sock.shutdown(socket.SHUT_RDWR)
    finally:
        connection.close()
    for _ in range(300):
        if not pending_job(cache, index):
            break
        time.sleep(0.01)
    assert not pending_job(cache, index), "aborted staging was not removed"
    after = {p.name for p in cache.glob("*/*.ts")}
    assert f"{index}.ts" not in after, "aborted segment was published"
    prior_neighbors = {f"{i}.ts" for i in range(prior_index + 1, prior_index + 3)}
    assert after <= before | prior_neighbors, "unexpected segment was published during abort"
    data = no_auth(client, url)
    cached = next(cache.glob(f"*/{index}.ts"))
    assert cached.read_bytes() == data and no_auth(client, url) == data
    assert not pending_job(cache, index)
    check_cache_bound(cache)
    probe_received(data, directory, fps, start, end)


def verify_contention(client, media_url, spans, cache, first, distant, fps, directory):
    first_url = urljoin(media_url, spans[first][2])
    distant_url = urljoin(media_url, spans[distant][2])
    assert not pending_job(cache, first) and not pending_job(cache, distant)
    before = {p.name for p in cache.glob("*/*.ts")}
    assert not {f"{first}.ts", f"{distant}.ts"} & before
    with ThreadPoolExecutor(max_workers=3) as pool:
        initial = pool.submit(no_auth, client, first_url)
        for _ in range(300):
            if pending_job(cache, first) or initial.done():
                break
            time.sleep(0.01)
        assert pending_job(cache, first) and not initial.done(), "contention missed active render"
        duplicate = pool.submit(no_auth, client, first_url)
        seek = pool.submit(no_auth, client, distant_url)
        for _ in range(300):
            check_cache_bound(cache)
            if all(request.done() for request in (initial, duplicate, seek)):
                break
            time.sleep(0.01)
        first_data = initial.result(timeout=65)
        assert first_data == duplicate.result(timeout=65), "duplicate request returned different bytes"
        seek_data = seek.result(timeout=65)
    check_cache_bound(cache)
    assert not pending_job(cache, first) and not pending_job(cache, distant)
    allowed = before | {f"{first}.ts", f"{distant}.ts"}
    assert {p.name for p in cache.glob("*/*.ts")} <= allowed, "distant requests rendered extra segments"
    probe_received(first_data, directory, fps, *spans[first][:2])
    probe_received(seek_data, directory, fps, *spans[distant][:2])


def verify_item(client, item, report, segment_seconds):
    name, item_id = item["Name"], item["Id"]
    source_path = Path(item["Path"])
    baseline = {r["expected"]: r for r in measure(source_path, 0, DURATION)}
    assert len(baseline) == DURATION
    result = client.playback(item_id)
    src, session = result["MediaSources"][0], result["PlaySessionId"]
    assert src.get("TranscodingUrl", "").startswith("/MetalFin/start/"), f"{name}: unexpected route {src.get('TranscodingUrl')}"
    assert src["SupportsTranscoding"] and not src["SupportsDirectStream"] and not src["SupportsDirectPlay"]
    master_url = urljoin(client.base, src["TranscodingUrl"])
    cache = client.root / "cache" / "metalfin-v1"
    pid = int((client.root / "server.pid").read_text())
    playstate(client, "", session, item_id, src["Id"])
    stopped = False
    try:
        master = fetch_master(client, src["TranscodingUrl"])
        variant = next(line for line in master.splitlines() if line and not line.startswith("#"))
        media_url = urljoin(master_url, variant)
        spans = parse_media(no_auth(client, media_url).decode())
        assert abs(spans[-1][1] - DURATION) < 0.06
        out_width, out_height, fps = ((1920, 1080, Fraction(60000, 1001)) if name == "Clock720"
                                      else (1280, 720, Fraction(60)))
        assert f"RESOLUTION={out_width}x{out_height}" in master
        if segment_seconds is not None:
            for start, end, _ in spans[:-1]:
                assert abs(end - start - segment_seconds) < 0.5 / float(fps), (name, start, end)
        windows = sample_windows(spans)
        order = list(dict.fromkeys(i for _, window in windows for i in window))
        trace = {"input": name, "duration": spans[-1][1], "playlist_segment_count": len(spans),
                 "first_segment_seconds": spans[0][1], "segments": [], "validation_windows": [], "checks": {}}
        report["clips"].append(trace)
        fetched = {}
        directory = client.root / "segments"
        for index in order:
            start, end, uri = spans[index]
            seek_to = 0 if index == 0 else start + min(1.37, (end - start) / 2)
            playstate(client, "/Progress", session, item_id, src["Id"], seek_to)
            before = time.monotonic()
            data = no_auth(client, urljoin(media_url, uri))
            elapsed = time.monotonic() - before
            path = directory / f"{name}-{index}.ts"
            path.write_bytes(data)
            streams = inspect_streams(path)
            video, audio = streams[:2]
            assert (video["codec_name"], video["width"], video["height"]) == ("h264", out_width, out_height)
            assert audio["codec_name"] == "aac"
            packet = packets(path, float(fps), start, end)
            if packet["video"]["count"] >= 2:
                assert Fraction(video["avg_frame_rate"]) == fps, video
            sample = {"segment": index, "seek": round(seek_to, 5), "window": [start, end],
                      "http_seconds": round(elapsed, 3), "bytes": len(data), "packets": packet, "events": []}
            fetched[index] = dict(sample, path=path)
            trace["segments"].append(sample)
            print(name, index, f"{elapsed:.3f}s", flush=True)
            for neighbor in (index - 1, index + 1):
                if neighbor not in fetched:
                    continue
                nearby = fetched[neighbor]["packets"]
                first, second = (nearby, packet) if neighbor < index else (packet, nearby)
                for kind in ("video", "audio"):
                    assert abs(first[kind]["end"] - second[kind]["first"]) < 0.00003, f"gap across adjacent {kind} segments"
            check_cache_bound(cache)
        check_url = urljoin(media_url, spans[order[-1]][2])
        assert no_auth(client, check_url) == data, "cached repeat request changed the segment"
        trace["checks"]["cached_repeat_identical"] = True
        for reason, window in windows:
            count = decode_window([fetched[i] for i in window], baseline, directory)
            trace["validation_windows"].append({"reason": reason, "segments": list(window), "events": count})
        used = set(fetched)
        retry_index = choose_cold_segment(spans, cache, used, order[-1])
        used.add(retry_index)
        start, end, uri = spans[retry_index]
        retry_aborted_segment(client, urljoin(media_url, uri), retry_index, cache, fps, start, end, directory, order[-1])
        trace["checks"]["aborted_request_retried_identically_from_cache"] = True
        first = choose_cold_segment(spans, cache, used, retry_index)
        used.add(first)
        distant = choose_cold_segment(spans, cache, used, first)
        used.add(distant)
        verify_contention(client, media_url, spans, cache, first, distant, fps, directory)
        trace["checks"]["concurrent_distant_seek_and_identical_duplicate"] = [first, distant]
        # Stop while a new, uncached segment is being encoded.
        pending_index = choose_cold_segment(spans, cache, used, distant, first)
        with ThreadPoolExecutor(max_workers=1) as pool:
            inflight = pool.submit(no_auth, client, urljoin(media_url, spans[pending_index][2]))
            for _ in range(300):
                if pending_job(cache, pending_index) or inflight.done():
                    break
                time.sleep(0.01)
            active = not inflight.done() and pending_job(cache, pending_index)
            assert active, "did not observe an active worker before stopping"
            check_cache_bound(cache)
            playstate(client, "/Stopped", session, item_id, src["Id"], spans[pending_index][0])
            stopped = True
            try:
                inflight.result(timeout=15)
            except HTTPError as ex:
                assert ex.code in (410, 499), ex.code
                trace["checks"]["cancelled_request_status"] = ex.code
            else:
                raise AssertionError("in-flight segment completed despite playback stop")
        revoked_master = urljoin(media_url, "master.m3u8")
        for _ in range(100):
            if not list(cache.iterdir()) and stopped_ticket(client, media_url) and stopped_ticket(client, revoked_master) and not worker_descendants(pid):
                break
            time.sleep(0.1)
        assert not list(cache.iterdir()) and stopped_ticket(client, media_url) and stopped_ticket(client, revoked_master) and not worker_descendants(pid)
        trace["checks"].update(stopped_cache_empty=True, stopped_ticket_404=True, stopped_children=[])
    finally:
        if not stopped:
            playstate(client, "/Stopped", session, item_id, src["Id"])


def run(root, port, report, only=None, segment_seconds=None):
    client = Client(root, port)
    clips = client.setup()
    configure(client)
    client.capabilities()
    before = fingerprints(client.root / "media")
    assert sorted(before) == sorted(k + ".mp4" for k in FIXTURES)
    control = Client(root, port, "TestControl")
    control.device = client.device
    control.login()
    control.capabilities()
    for clip in clips:
        native_check(control.playback(clip["Id"])["MediaSources"][0])
        control.call(f"/Videos/{clip['Id']}/stream?static=true", method="HEAD", raw=True)
    report["non_hills_same_device_direct"] = True
    client.login()  # A same-device login rotates Jellyfin's previous access token.
    client.capabilities()
    for item in sorted(clips, key=lambda x: x["Name"]):
        if only is None or item["Name"] == only:
            verify_item(client, item, report, segment_seconds)
    assert fingerprints(client.root / "media") == before
    assert {i["Id"] for i in client.list_media()} == {i["Id"] for i in clips}
    report["original_hashes_unchanged"] = before
    report["library_item_count"] = len(clips)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=18497)
    parser.add_argument("--clip", choices=list(FIXTURES))
    parser.add_argument("--segment-seconds", type=float, help="expected duration of full HLS segments")
    args = parser.parse_args()
    evidence = {"client": "simulated Hills 1.11.0 HTTP DeviceProfile, 20 Mbps", "clips": []}
    try:
        run(args.root, args.port, evidence, args.clip, args.segment_seconds)
        evidence["success"] = True
    finally:
        (args.root / ("result-" + args.clip + ".json" if args.clip else "result.json")).write_text(json.dumps(evidence, indent=2, allow_nan=False))
