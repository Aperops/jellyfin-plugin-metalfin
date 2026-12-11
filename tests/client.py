"""HTTP client for a disposable upstream Jellyfin instance. Never uses production credentials."""
import json
import secrets
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, build_opener, ProxyHandler

PLUGIN = "13788adf-44ce-459a-a2c4-5b850dfb5c84"
PROFILE = {
    "Name": "Simulated Hills HLS Android",
    "MaxStreamingBitrate": 20_000_000, "MaxStaticBitrate": 20_000_000,
    "DirectPlayProfiles": [{"Type": "Video", "Container": "mp4,mov", "VideoCodec": "h264",
                             "AudioCodec": "aac"}],
    "TranscodingProfiles": [{"Type": "Video", "Context": "Streaming", "Protocol": "hls",
                             "Container": "ts", "VideoCodec": "h264", "AudioCodec": "aac",
                             "MaxAudioChannels": "2", "MinSegments": 1, "SegmentLength": 4}],
    "CodecProfiles": [], "ContainerProfiles": [], "SubtitleProfiles": []
}


class Client:
    def __init__(self, root, port=18497, name="Hills"):
        self.root = Path(root).resolve()
        if self.root.parent != Path("/private/tmp") or not self.root.name.startswith("jf-hills-e2e."):
            raise ValueError("Use a dedicated /private/tmp/jf-hills-e2e.* directory")
        if not 1024 < port < 65536 or port in (8096, 8920):
            raise ValueError("Use an unprivileged temporary test port")
        self.base = f"http://127.0.0.1:{port}/"
        self.http = build_opener(ProxyHandler({}))
        self.name, self.token, self.uid = name, "", ""
        self.device = "isolated-" + name

    def call(self, path, body=None, method=None, raw=False):
        url = urljoin(self.base, path)
        if urlsplit(url).netloc != urlsplit(self.base).netloc:
            raise ValueError("Refusing a cross-origin URL")
        auth = f'MediaBrowser Client="{self.name}", Device="Simulated Android", DeviceId="{self.device}", Version="1.11.0"'
        if self.token:
            auth += f', Token="{self.token}"'
        data = json.dumps(body).encode() if body is not None else None
        request = Request(url, data, {"Authorization": auth, "Content-Type": "application/json"}, method=method)
        try:
            with self.http.open(request, timeout=120) as resp:
                payload = resp.read()
        except HTTPError as exc:
            # URLs can carry access tokens and playback tickets. Keep them out of diagnostic output.
            raise RuntimeError(f"{method or ('POST' if data else 'GET')} {urlsplit(path).path.split('/')[1:3]} "
                               f"HTTP {exc.code} {exc.read(280).decode(errors='replace')}") from None
        return payload if raw else (json.loads(payload) if payload else None)

    def login(self):
        pw = (self.root / "admin-password").read_text()
        data = self.call("/Users/AuthenticateByName", {"Username": "test-admin", "Pw": pw})
        self.token, self.uid = data["AccessToken"], data["User"]["Id"]
        info = self.call("/System/Info")
        assert Path(info["CachePath"]).resolve() == self.root / "cache", "wrong server"

    def capabilities(self):
        self.call("/Sessions/Capabilities/Full", {"PlayableMediaTypes": ["Video", "Audio"],
                  "SupportedCommands": [], "SupportsMediaControl": True, "DeviceProfile": PROFILE})

    def list_media(self):
        return self.call("/Items?" + urlencode({"Recursive": "true", "IncludeItemTypes": "Video,Movie",
                         "UserId": self.uid, "Fields": "Path,MediaStreams,MediaSources"}))["Items"]

    def setup(self, expected_names=("Clock720", "Clock480")):
        state = self.call("/System/Info/Public")
        if not state.get("StartupWizardCompleted"):
            self.call("/Startup/Configuration", {"UICulture": "en-US", "MetadataCountryCode": "US",
                      "PreferredMetadataLanguage": "en"})
            self.call("/Startup/User")
            pw = secrets.token_urlsafe(24)
            p = self.root / "admin-password"
            p.touch(mode=0o600, exist_ok=True)
            p.write_text(pw)
            self.call("/Startup/User", {"Name": "test-admin", "Password": pw})
            self.call("/Startup/RemoteAccess", {"EnableRemoteAccess": False, "EnableAutomaticPortMapping": False})
            self.call("/Startup/Complete", {}, "POST")
        self.login()
        folders = self.call("/Library/VirtualFolders")
        if not any(f["Name"] == "Synthetic" for f in folders):
            opts = {"EnableRealtimeMonitor": False, "EnableInternetProviders": False,
                    "SaveLocalMetadata": False, "PathInfos": [{"Path": str(self.root / "media")}]}
            q = urlencode({"name": "Synthetic", "collectionType": "homevideos", "refreshLibrary": "true"})
            self.call("/Library/VirtualFolders?" + q, {"LibraryOptions": opts})
        for attempt in range(60):
            rows = self.list_media()
            selected = [i for i in rows if Path(i["Path"]).stem in expected_names]
            if len(selected) == len(expected_names) and all(i.get("MediaStreams") for i in selected):
                return selected
            if attempt == 10:
                # The first scan can race a newly created library during initial setup.
                self.call("/Library/Refresh", method="POST")
            time.sleep(1)
        raise RuntimeError(f"Timed out indexing synthetic videos {expected_names}")

    def playback(self, item_id, start=0, profile=None):
        return self.call(f"/Items/{item_id}/PlaybackInfo?UserId={self.uid}", {
            "UserId": self.uid, "DeviceProfile": PROFILE if profile is None else profile, "StartTimeTicks": int(start * 1e7),
            "MaxStreamingBitrate": 20_000_000, "EnableDirectPlay": True, "EnableDirectStream": True,
            "EnableTranscoding": True, "AllowVideoStreamCopy": True, "AllowAudioStreamCopy": True})


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("root")
    parser.add_argument("--port", type=int, default=18497)
    args = parser.parse_args()
    c = Client(args.root, args.port)
    rows = c.setup()
    c.capabilities()
    for row in rows:
        media = c.playback(row["Id"])["MediaSources"][0]
        print(row["Name"], [(s.get("Width"), s.get("Height"), s.get("AverageFrameRate"),
              s.get("RealFrameRate"), s.get("VideoRange"), s.get("BitDepth")) for s in media["MediaStreams"]
              if s["Type"] == "Video"], media.get("SupportsDirectPlay"), bool(media.get("TranscodingUrl")))
