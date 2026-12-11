"""Run a Jellyfin 12.4 test server using only the supplied private temporary directory."""
import argparse
import os
import sys
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, ElementTree

from markers import BIN, FIXTURES, encode_fixture


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("--port", type=int, default=18497)
    parser.add_argument("--fixtures-only", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    if root.parent != Path("/private/tmp") or not root.name.startswith("jf-hills-e2e."):
        parser.error("Create an isolated root with mktemp -d /private/tmp/jf-hills-e2e.XXXXXXXX")
    if not 1024 < args.port < 65536 or args.port in (8096, 8920):
        parser.error("Choose an unprivileged test port different from the Jellyfin defaults.")
    for name in ("config", "data", "cache", "logs", "media", "segments", "xdg", "temp"):
        (root / name).mkdir(exist_ok=True)
    if args.fixtures_only:
        for name, (size, fps) in FIXTURES.items():
            if not (root / "media" / (name + ".mp4")).exists():
                encode_fixture(root / "media", name, size, fps)
        return
    path = root / "config" / "network.xml"
    network = Element("NetworkConfiguration")
    for key, value in {"RequireHttps": "false", "EnableIPv4": "true", "EnableIPv6": "false",
                       "EnableRemoteAccess": "false", "EnableUPnP": "false",
                       "AutoDiscovery": "false", "InternalHttpPort": str(args.port),
                       "PublicHttpPort": str(args.port)}.items():
        SubElement(network, key).text = value
    SubElement(SubElement(network, "LocalNetworkAddresses"), "string").text = "127.0.0.1"
    ElementTree(network).write(path, encoding="utf-8", xml_declaration=True)
    env = dict(os.environ, XDG_CACHE_HOME=str(root / "xdg"), TMPDIR=str(root / "temp"),
               XDG_DATA_HOME=str(root / "xdg"), XDG_CONFIG_HOME=str(root / "xdg"),
               DOTNET_CLI_HOME=str(root / "xdg"),
               HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
               ALL_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost")
    cmd = [str(BIN / "jellyfin"), "--nowebclient", "--nonetchange", "--service",
           "--datadir", str(root / "data"), "--configdir", str(root / "config"),
           "--cachedir", str(root / "cache"), "--logdir", str(root / "logs"),
           "--ffmpeg", str(BIN / "ffmpeg")]
    (root / "server.pid").write_text(str(os.getpid()))
    os.chdir(root)
    with (root / "server.log").open("a") as output:
        os.dup2(output.fileno(), sys.stdout.fileno())
        os.dup2(output.fileno(), sys.stderr.fileno())
        os.execve(cmd[0], cmd, env)


if __name__ == "__main__":
    main()
