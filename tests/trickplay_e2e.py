"""Verify native, relayed, and on-demand images against a private Jellyfin server."""
import argparse
import json
import re
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request
from uuid import UUID

from client import Client, PLUGIN, PROFILE
from markers import BIN
from playback_e2e import configure, playstate


def ffmpeg(*args, data=None):
    return subprocess.run([str(BIN / "ffmpeg"), "-nostdin", "-v", "error", *args], input=data,
                          stdout=subprocess.PIPE, check=True).stdout


def seed_native(client, row):
    """Install only known fixture data, without starting any extraction task."""
    item = str(UUID(row["Id"]))
    source = client.root / "media" / "Clock720.mp4"
    chapter = client.root / "chapter.jpg"
    chapter.write_bytes(ffmpeg("-ss", "20", "-i", str(source), "-frames:v", "1", "-vf", "scale=320:180",
                              "-f", "mjpeg", "pipe:1"))
    dbroot = client.root / "data" / "data"
    tiles = dbroot / "trickplay" / item[:2] / item / "320 - 2x1"
    tiles.mkdir(parents=True, exist_ok=True)
    ffmpeg("-y", "-i", str(source), "-vf", "fps=1/10:start_time=0,scale=320:180,tile=2x1",
           "-start_number", "0", str(tiles / "%d.jpg"))
    sheets = sorted(tiles.glob("*.jpg"))
    assert len(sheets) == 4, "fixture should have four sheets"
    with sqlite3.connect(dbroot / "jellyfin.db") as db:
        db.execute("INSERT OR REPLACE INTO TrickplayInfos VALUES (?,320,180,2,1,7,10000,64000)", (item.upper(),))
        db.execute("INSERT OR REPLACE INTO Chapters VALUES (?,0,200000000,?,?,?)",
                   (item.upper(), "Synthetic chapter", str(chapter), "2026-01-01 00:00:00"))
    return chapter.read_bytes(), [sheet.read_bytes() for sheet in sheets]


def response(client, url, expected=200, method="GET", authenticated=False, byte_range=None):
    # Client.call() authenticates API requests. HLS probes can use the ticket alone.
    headers = {}
    if authenticated and client.token:
        headers["Authorization"] = (f'MediaBrowser Client="{client.name}", Device="Simulated Android", '
                                    f'DeviceId="{client.device}", Version="1.11.0", Token="{client.token}"')
    if byte_range:
        headers["Range"] = byte_range
    try:
        with client.http.open(Request(urljoin(client.base, url), headers=headers, method=method), timeout=35) as result:
            assert result.status == expected, f"expected HTTP {expected}, got {result.status}"
            data = result.read()
            return result.headers, data
    except HTTPError as exc:
        assert exc.code == expected, f"expected HTTP {expected}, got {exc.code}"
        return exc.headers, b""


def read_master(client, master, enabled):
    is_start = master.startswith("/MetalFin/start/") or "/MetalFin/start/" in master
    if is_start:
        response(client, master, 401)
    _, body = response(client, master, authenticated=is_start)
    text = body.decode()
    assert "video.m3u8" in text
    image = re.search(r'^#EXT-X-IMAGE-STREAM-INF:.*URI="([^"]+)"$', text, re.MULTILINE)
    assert bool(image) == enabled, "unexpected image rendition presence"
    if image:
        assert "ApiKey" not in text and "Token" not in text
        return urljoin(urljoin(client.base, master), image[1])


def check_images(client, url, expected_layout):
    _, body = response(client, url)
    text = body.decode()
    spans, names, duration = [], [], 0
    for line in text.splitlines():
        if line.startswith("#EXTINF:"):
            duration += float(line.removeprefix("#EXTINF:").removesuffix(","))
        elif line and not line.startswith("#"):
            names.append(urljoin(url, line))
            spans.append(duration)
    assert "#EXT-X-ENDLIST" in text and "#EXT-X-IMAGES-ONLY" in text
    assert f"LAYOUT={expected_layout},DURATION=10" in text
    assert not any("?" in name for name in names), "tile URIs should inherit the session path"
    return spans, names


def jpeg(client, url, authenticated=False):
    headers, data = response(client, url, authenticated=authenticated)
    assert headers.get_content_type() == "image/jpeg"
    assert data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")
    return data


def image_distance(left, right):
    assert len(left) == len(right) and len(left) > 0
    return sum(abs(l - r) for l, r in zip(left, right)) / len(left)


def verify_image_time(client, image):
    clip = str(client.root / "media" / "Clock480.mp4")
    output = ("-vf", "scale=32:18", "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1")
    pixels = ffmpeg("-f", "mjpeg", "-i", "pipe:0", *output, data=image)
    targets = [ffmpeg("-ss", str(t), "-i", clip, *output) for t in (0, 20, 40, 60)]
    distances = [image_distance(pixels, target) for target in targets]
    assert distances[2] < 4 and distances[2] < min(distances[0], distances[1], distances[3]), distances
    return [round(distance, 2) for distance in distances]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=18526)
    args = parser.parse_args()
    hills = Client(args.root, args.port)
    hills.device += "-" + secrets.token_hex(4)
    fixtures = ("Clock480", "Clock720", "ClockPQ") if (hills.root / "media" / "ClockPQ.mp4").is_file() else ("Clock480", "Clock720")
    rows = {row["Name"]: row for row in hills.setup(fixtures)}
    hills.capabilities()
    cfg = hills.call(f"/Plugins/{PLUGIN}/Configuration")
    hills.call(f"/Plugins/{PLUGIN}/Configuration", {**cfg, "Enabled": False})

    restored_chapter, sheets = seed_native(hills, rows["Clock720"])
    known, missing = rows["Clock720"]["Id"], rows["Clock480"]["Id"]
    known_details, missing_details = f"/Items/{known}", f"/Items/{missing}"

    def native_tile(item, index):
        return f"/Videos/{item}/Trickplay/320/{index}.jpg?MediaSourceId={item}"

    poster_path, chapter_path = known_details + "/Images/Primary", known_details + "/Images/Chapter/0"
    known_dto = hills.call(known_details)
    assert known_dto["Chapters"][0]["StartPositionTicks"] == 200000000
    poster = hills.call(poster_path, raw=True)
    assert hills.call(chapter_path, raw=True) == restored_chapter
    assert jpeg(hills, native_tile(known, 2), True) == sheets[2]
    assert not hills.call(missing_details).get("Trickplay")
    response(hills, native_tile(missing, 4), 404, authenticated=True)
    native = hills.playback(known)["MediaSources"][0]

    configure(hills)
    assert hills.call(known_details)["Trickplay"] == known_dto["Trickplay"]
    assert hills.call(known_details)["Chapters"] == known_dto["Chapters"]
    assert hills.call(poster_path, raw=True) == poster
    assert hills.call(chapter_path, raw=True) == restored_chapter
    synthetic = hills.call(missing_details)["Trickplay"][missing]["320"]
    assert synthetic["TileWidth"] == synthetic["TileHeight"] == 1
    assert synthetic["ThumbnailCount"] == 7 and synthetic["Interval"] == 10000
    response(hills, native_tile(missing, 4), 404, authenticated=True)
    other_client = Client(args.root, args.port, "Other")
    other_client.login()
    assert not other_client.call(missing_details).get("Trickplay")

    # A client can select direct play for this file while its account still permits transcoding.
    unenhanced = hills.call(f"/Items/{missing}/PlaybackInfo", {
        "UserId": hills.uid, "DeviceProfile": PROFILE, "EnableTranscoding": False})
    direct_source = unenhanced["MediaSources"][0]
    assert direct_source["SupportsDirectPlay"] and not direct_source.get("TranscodingUrl")
    direct_state = {"ItemId": missing, "MediaSourceId": missing, "PlaySessionId": unenhanced["PlaySessionId"],
                    "PlayMethod": "DirectPlay", "CanSeek": True, "PositionTicks": 0}
    _, packet = response(hills, f"/Videos/{missing}/stream?Static=true&MediaSourceId={missing}",
                         206, authenticated=True, byte_range="bytes=0-1023")
    assert len(packet) == 1024 and packet[4:8] == b"ftyp"
    hills.call("/Sessions/Playing", direct_state)
    direct_image = jpeg(hills, native_tile(missing, 4), True)
    assert verify_image_time(hills, direct_image)[2] < 4
    other_device = Client(args.root, args.port)
    other_device.device += "-other-" + secrets.token_hex(4)
    other_device.login()
    response(other_device, native_tile(missing, 4), 404, authenticated=True)
    response(hills, native_tile(missing, 4).replace("MediaSourceId=" + missing, "MediaSourceId=" + known),
             404, authenticated=True)
    assert jpeg(hills, native_tile(missing, 4), True) == direct_image
    path = hills.root / "media" / "Clock480.mp4"
    original, replacement = hills.root / "original480.mp4", hills.root / "replacement480.mp4"
    ffmpeg("-y", "-i", str(path), "-vf", "negate", "-c:v", "libx264", "-preset", "ultrafast", "-threads:v", "2",
           "-c:a", "copy", str(replacement))
    path.replace(original)
    try:
        replacement.replace(path)
        assert jpeg(hills, native_tile(missing, 4), True) != direct_image, "cache served old pixels after source replacement"
    finally:
        original.replace(path)
    assert jpeg(hills, native_tile(missing, 4), True) == direct_image
    hills.call("/Sessions/Playing/Stopped", direct_state)
    response(hills, native_tile(missing, 4), 404, authenticated=True)

    known_stream = hills.playback(known)["MediaSources"][0]
    assert known_stream["Id"] == native["Id"] == known
    known_master = known_stream["TranscodingUrl"]
    read_master(hills, known_master, False)
    known_images = read_master(hills, known_master + "?EnableTrickplay=true", True)
    spans, tiles = check_images(hills, known_images, "2x1")
    assert spans[:3] == [20, 40, 60] and 67 <= spans[-1] < 67.1
    assert [jpeg(hills, tile) for tile in tiles] == sheets
    native_playlist = f"/Videos/{known}/Trickplay/320/tiles.m3u8?MediaSourceId={known}"
    assert b"#EXT-X-IMAGES-ONLY" in hills.call(native_playlist, raw=True)

    missing_playback = hills.call(f"/Items/{missing}/PlaybackInfo?EnableTrickplay=true", {
        "UserId": hills.uid, "DeviceProfile": PROFILE, "EnableTranscoding": True})
    missing_stream = missing_playback["MediaSources"][0]
    assert missing_stream["Id"] == missing
    missing_master = missing_stream["TranscodingUrl"]
    image_playlist = read_master(hills, missing_master, True)
    spans, tiles = check_images(hills, image_playlist, "1x1")
    assert spans == [10, 20, 30, 40, 50, 60, 67]
    response(hills, tiles[4], method="HEAD")
    response(hills, native_tile(missing, 4), 401)
    response(other_client, native_tile(missing, 4), 404, authenticated=True)
    response(hills, native_tile(missing, 4).replace("MediaSourceId=" + missing, "MediaSourceId=" + known),
             404, authenticated=True)
    generated = jpeg(hills, tiles[4])
    decoded = subprocess.run([str(BIN / "ffprobe"), "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
                              "-show_entries", "stream=width,height", "-of", "json"], input=generated,
                             stdout=subprocess.PIPE, check=True)
    expected_size = {"width": synthetic["Width"], "height": synthetic["Height"]}
    assert json.loads(decoded.stdout)["streams"] == [expected_size]
    assert jpeg(hills, native_tile(missing, 4), True) == generated
    assert jpeg(hills, tiles[4]) == generated
    errors = verify_image_time(hills, generated)
    response(hills, urljoin(image_playlist, "7.jpg"), 404)
    response(hills, urljoin(image_playlist, "-1.jpg"), 404)
    response(hills, image_playlist.replace("/320/", "/321/"), 404)
    response(hills, re.sub(r"/hls/[^/]+/", "/hls/" + "f" * 48 + "/", tiles[4]), 404)

    other_user = Client(args.root, args.port)
    other_user.device += "-" + secrets.token_hex(4)
    pw = secrets.token_urlsafe(16)
    name = "trickplay-probe-" + secrets.token_hex(4)
    hills.call("/Users/New", {"Name": name, "Password": pw})
    login = other_user.call("/Users/AuthenticateByName", {"Username": name, "Pw": pw})
    other_user.token = login["AccessToken"]
    response(other_user, tiles[4], 404, authenticated=True)
    response(other_user, native_tile(missing, 4), 404, authenticated=True)

    configured = hills.call(f"/Plugins/{PLUGIN}/Configuration")
    hills.call(f"/Plugins/{PLUGIN}/Configuration", {**configured, "AllowedUserIds": []})
    response(hills, tiles[4], 404)
    response(hills, native_tile(missing, 4), 404, authenticated=True)
    hills.call(f"/Plugins/{PLUGIN}/Configuration", configured)

    assert not list((hills.root / "cache" / "metalfin-v1").rglob("*.ts")), "thumbnail started a video encode"
    session = missing_playback["PlaySessionId"]
    playstate(hills, "", session, missing, missing)
    playstate(hills, "/Stopped", session, missing, missing)
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        try:
            response(hills, tiles[4], 404)
            break
        except AssertionError:
            time.sleep(0.1)
    else:
        raise AssertionError("thumbnail session survived PlaybackStopped")

    response(hills, native_tile(missing, 4), 404, authenticated=True)
    print(json.dumps({"poster_chapter_bytes_preserved": True, "native_sheet_count": len(sheets),
                      "native_and_hls_jpeg_match": True, "generated_matches_40s_rgb_error_0_20_40_60": errors,
                      "read_only_inventory_and_head": True, "no_video_encode": True,
                      "native_direct_play_thumbnail_and_device_binding": True,
                      "native_thumbnail_invalidates_on_source_replacement": True,
                      "wrong_ticket_source_index_account": "404", "unauthenticated_native_tile": "401",
                      "stopped_or_revoked_ticket_and_native_fallback": "404"}, indent=2))


if __name__ == "__main__":
    main()
