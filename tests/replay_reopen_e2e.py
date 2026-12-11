"""Verify authenticated same-page HLS reopening security and lifecycle invariants."""
import argparse
import os
import re
import secrets
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import Request

from client import Client, PLUGIN
from playback_e2e import configure, no_auth, playstate, stopped_ticket


def extract_ticket(master_text):
    match = re.search(r'\.\./\.\./hls/([0-9a-f]{48})/video\.m3u8', master_text)
    assert match, f"Expected relative HLS ticket URI in master playlist:\n{master_text}"
    return match[1]


def http_status(client, path, authenticated=True):
    headers = {}
    if authenticated and client.token:
        headers["Authorization"] = (
            f'MediaBrowser Client="{client.name}", Device="Simulated Android", '
            f'DeviceId="{client.device}", Version="1.11.0", Token="{client.token}"'
        )
    req = Request(urljoin(client.base, path), headers=headers)
    try:
        with client.http.open(req, timeout=30) as resp:
            return resp.status, resp.read().decode()
    except HTTPError as exc:
        return exc.code, ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=18497)
    args = parser.parse_args()

    hills = Client(args.root, args.port)
    hills.device += "-" + secrets.token_hex(4)
    rows = {row["Name"]: row for row in hills.setup(("Clock480",))}
    row = rows["Clock480"]
    configure(hills)
    cfg = hills.call(f"/Plugins/{PLUGIN}/Configuration")

    # Create a second allowed Hills user + same-user different device + non-Hills client
    other_pw = secrets.token_urlsafe(12)
    other_user_id = hills.call("/Users/New", {"Name": "reopen-other-" + secrets.token_hex(4), "Password": other_pw})["Id"]
    cfg["AllowedUserIds"] = list(set(cfg.get("AllowedUserIds", [])) | {hills.uid, other_user_id})
    hills.call(f"/Plugins/{PLUGIN}/Configuration", cfg)

    other_user = Client(args.root, args.port)
    other_user.device = hills.device
    pw_user = hills.call("/Users")
    other_name = next(u["Name"] for u in pw_user if u["Id"] == other_user_id)
    auth = other_user.call("/Users/AuthenticateByName", {"Username": other_name, "Pw": other_pw})
    other_user.token, other_user.uid = auth["AccessToken"], auth["User"]["Id"]

    other_device = Client(args.root, args.port)
    other_device.device += "-other-" + secrets.token_hex(4)
    other_device.login()

    wrong_client = Client(args.root, args.port, "WrongClient")
    wrong_client.device = hills.device

    hills.login()
    hills.capabilities()

    info = hills.playback(row["Id"])
    src = info["MediaSources"][0]
    play_session = info["PlaySessionId"]
    transcoding_url = src.get("TranscodingUrl") or ""
    assert transcoding_url.startswith("/MetalFin/start/"), transcoding_url

    cache = hills.root / "cache" / "metalfin-v1"

    # 1. Anonymous, wrong user, and wrong device must be rejected
    assert http_status(hills, transcoding_url, authenticated=False)[0] == 401
    assert http_status(other_user, transcoding_url, authenticated=True)[0] == 403
    assert http_status(other_device, transcoding_url, authenticated=True)[0] == 403

    # 2. Concurrent duplicate GETs on active offer reuse the exact same ticket
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(http_status, hills, transcoding_url, True)
        f2 = pool.submit(http_status, hills, transcoding_url, True)
        s1, m1 = f1.result(timeout=15)
        s2, m2 = f2.result(timeout=15)
    assert s1 == 200 and s2 == 200 and m1 == m2
    ticket1 = extract_ticket(m1)
    master1 = urljoin(hills.base, transcoding_url)
    media1 = urljoin(master1, f"../../hls/{ticket1}/video.m3u8")
    seg1 = no_auth(hills, urljoin(media1, "0.ts"))
    assert len(seg1) >= 188 and seg1[0] == 0x47
    assert len(list(cache.glob("*/spec.json"))) == 1

    # 3. Stop retires ticket1 permanently and cleans cache
    playstate(hills, "", play_session, row["Id"], src["Id"])
    playstate(hills, "/Stopped", play_session, row["Id"], src["Id"])
    for _ in range(100):
        if not list(cache.iterdir()) and stopped_ticket(hills, media1) and stopped_ticket(hills, urljoin(media1, "master.m3u8")):
            break
        time.sleep(0.05)
    assert not list(cache.iterdir())
    assert stopped_ticket(hills, media1) and stopped_ticket(hills, urljoin(media1, "0.ts"))

    # 4. Same-page replay via start endpoint mints a distinct ticket2 and still cleans up on Stop with original PlaySessionId
    s3, m3 = http_status(hills, transcoding_url, authenticated=True)
    assert s3 == 200
    ticket2 = extract_ticket(m3)
    assert ticket2 != ticket1, "Replay reused retired ticket"
    media2 = urljoin(master1, f"../../hls/{ticket2}/video.m3u8")
    seg2 = no_auth(hills, urljoin(media2, "0.ts"))
    assert len(seg2) >= 188 and seg2[0] == 0x47
    playstate(hills, "/Progress", play_session, row["Id"], src["Id"], 1.5)
    playstate(hills, "/Stopped", play_session, row["Id"], src["Id"])
    for _ in range(100):
        if not list(cache.iterdir()) and stopped_ticket(hills, media2) and stopped_ticket(hills, urljoin(media2, "master.m3u8")):
            break
        time.sleep(0.05)
    assert not list(cache.iterdir()) and stopped_ticket(hills, media2)

    # 5. Non-Hills client on same device is rejected (403)
    wrong_client.login()
    assert http_status(wrong_client, transcoding_url, authenticated=True)[0] == 403
    hills.login()
    hills.capabilities()

    # 6. Config change invalidates the offer
    updated_cfg = dict(cfg, VideoBitrate480To720=cfg["VideoBitrate480To720"] + 1000)
    hills.call(f"/Plugins/{PLUGIN}/Configuration", updated_cfg)
    assert http_status(hills, transcoding_url, authenticated=True)[0] == 403
    hills.call(f"/Plugins/{PLUGIN}/Configuration", cfg)

    # 7. File modification invalidates a fresh offer
    info2 = hills.playback(row["Id"])
    offer2_url = info2["MediaSources"][0]["TranscodingUrl"]
    playstate(hills, "/Stopped", info2["PlaySessionId"], row["Id"], info2["MediaSources"][0]["Id"])
    clip = Path(row["Path"])
    stat = clip.stat()
    try:
        os.utime(clip, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        assert http_status(hills, offer2_url, authenticated=True)[0] == 404
    finally:
        os.utime(clip, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    hills.call(f"/Users/{other_user_id}", method="DELETE")
    print("replay_reopen_e2e: all security & lifecycle invariants passed")


if __name__ == "__main__":
    main()
