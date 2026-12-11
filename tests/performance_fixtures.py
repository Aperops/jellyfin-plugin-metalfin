"""Prepare identical 8-bit / Main 10 inputs in two empty, disposable Jellyfin roots."""
import argparse
import os
from pathlib import Path

from client import Client
from hdr_fixtures import CASES, make_source
from markers import FIXTURES, encode_fixture
from performance_ab import MODES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    # Client validates both pathnames and refuses production directories.
    base, candidate = (Client(root).root / "media" for root in (args.baseline, args.candidate))
    if base == candidate:
        parser.error("supply two separate test roots")
    for folder in (base, candidate):
        folder.mkdir(exist_ok=True)
    for name in MODES:
        source = base / (name + ".mp4")
        target = candidate / source.name
        if target.exists() and (not source.exists() or not target.samefile(source)):
            parser.error(f"{name} already exists independently in the candidate root")
        if not source.exists():
            if name in FIXTURES:
                encode_fixture(base, name, *FIXTURES[name])
            else:
                width, height, rate, *colour = CASES[name.removesuffix("Long")]
                make_source(base, name, (width, height, rate if name == "Grey10Long" else "30000/1001",
                                         *colour), duration=47)
        if not target.exists():
            os.link(source, target)


if __name__ == "__main__":
    main()
