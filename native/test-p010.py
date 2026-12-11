"""Run the native hardware checks on an Apple Silicon Mac (from any directory)."""

from array import array
from pathlib import Path
import hashlib
import random
import subprocess
import tempfile

BINARY = Path(__file__).resolve().with_name("jellyfin-metalfin-vt")


def command(width, height, out_width, out_height, mode):
    return [str(BINARY), "--width", str(width), "--height", str(height),
            "--out-width", str(out_width), "--out-height", str(out_height),
            "--in-fps", "24", "--out-fps", "60", "--video-mode", mode]


def verify_cut():
    width, height, out_width, out_height = 854, 480, 1280, 720
    codes = [(65, 501, 517), (939, 523, 497)]
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
        for luma, cb, cr in codes:
            y = array("H", [luma << 6]) * (width * height)
            uv = array("H", [cb << 6, cr << 6]) * (width * height // 4)
            y.tofile(source)
            uv.tofile(source)
        source.seek(0)
        subprocess.run(command(width, height, out_width, out_height, "pq10"),
                       stdin=source, stdout=output, check=True)
        pixels = out_width * out_height
        frame_bytes = pixels * 3
        assert output.tell() == 5 * frame_bytes, "two 24 fps frames must produce five 60 fps frames"
        # 0, 1/60 and 2/60 are before the next source PTS (1/24).
        for i, expected in enumerate([codes[0]] * 3 + [codes[1]] * 2):
            output.seek(i * frame_bytes + 2 * (pixels // 2))
            y = array("H")
            y.fromfile(output, 1)
            output.seek(i * frame_bytes + 2 * pixels + pixels // 2)
            uv = array("H")
            uv.fromfile(output, 2)
            assert (y[0], uv[0], uv[1]) == tuple(code << 6 for code in expected), f"cut at frame {i}"
    print("Hard cut held the correct 10-bit picture on all five timestamps.")


def verify_moving_gradations():
    width, height, out_width, out_height = 640, 480, 960, 720
    levels = [64, 65, 80, 128, 256, 400, 401, 402, 403, 404, 510, 512, 600, 720, 800, 920, 939, 940]
    rng = random.Random(8)
    patches = [rng.choices(levels, k=width // 8 + 1) for _ in range(height // 16)]
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
        for dx in (0, 20):
            for y in range(height):
                row = array("H", [patches[y // 16][max(0, x-dx) // 8] << 6 for x in range(width)])
                row.tofile(source)
            (array("H", [512 << 6]) * (width * height // 2)).tofile(source)
        source.seek(0)
        subprocess.run(command(width, height, out_width, out_height, "pq10"),
                       stdin=source, stdout=output, check=True)
        for frame, dx in enumerate((0, 8, 16)):
            matched = {level: [0, 0] for level in levels}
            for y in range(24, height-24, 16):
                out_y = round((y+0.5) * out_height/height - 0.5)
                output.seek(frame * out_width * out_height * 3 + out_y * out_width * 2)
                row = array("H")
                row.fromfile(output, out_width)
                for x in range(36, width-64, 8):
                    level = patches[y // 16][x // 8]
                    out_x = round((x+dx+0.5) * out_width/width - 0.5)
                    matched[level][0] += row[out_x] == level << 6
                    matched[level][1] += 1
            # Permit individual block-matching errors across hardware revisions.
            assert all(n and exact/n >= 0.95 for exact,n in matched.values()), (frame, matched)
    print("Moving patch centers retained all 18 dark, midrange and highlight codes at phases 0, 0.4 and 0.8.")


def verify_chroma_siting():
    width, height, out_width, out_height = 640, 480, 960, 720
    y_plane = array("H", [404 << 6]) * (width * height)
    with tempfile.TemporaryFile() as source:
        y_plane.tofile(source)
        for y in range(height // 2):
            ramp = y % 16
            row = array("H", [(300 + 24*ramp) << 6, (720 - 24*ramp) << 6]) * (width // 2)
            row.tofile(source)
        results = {}
        for site, center in (("left", 0.5), ("topleft", 0.25)):
            args = command(width, height, out_width, out_height, "hlg10")
            source.seek(0)
            with tempfile.TemporaryFile() as output:
                subprocess.run(args + ["--max-output-frames", "1", "--chroma-location", site],
                               stdin=source, stdout=output, check=True)
                actual = []
                for row in range(5, 18):
                    src_y = (row + center) * height / out_height - center
                    cb = round(300 + 24 * src_y)
                    cr = round(720 - 24 * src_y)
                    output.seek((out_width * out_height + out_width * row + 20) * 2)
                    uv = array("H")
                    uv.fromfile(output, 2)
                    assert abs((uv[0] >> 6) - cb) <= 1 and abs((uv[1] >> 6) - cr) <= 1, (site, row, uv)
                    actual.append(uv[0] >> 6)
                results[site] = actual
        assert all(b-a == 2 for a,b in zip(results["left"], results["topleft"])), results
    print("Left and top-left vertical chroma ramps matched their sample coordinates.")


def verify_exact_holds():
    width, height, out_width, out_height = 640, 480, 960, 720
    luma = array("H", [(64 + ((x//7 + y//11) % 64)*12) << 6 for y in range(height) for x in range(width)])
    chroma = array("H", [503 << 6, 518 << 6]) * (width*height//4)
    first = luma + chroma
    second = first[:]
    third = first[:]
    # These pixels deliberately miss the fixed sample grid used for cuts.
    second[width*7+3] += 1 << 6
    third[width*height+width*5+9] += 1 << 6
    sequence = [first, first, second, second, third, first, first, first]
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
        for picture in sequence:
            picture.tofile(source)
        source.seek(0)
        args = command(width, height, out_width, out_height, "pq10")
        args[args.index("--in-fps")+1] = "30"
        result = subprocess.run(args, stdin=source, stdout=output, stderr=subprocess.PIPE, check=True)
        # At 2x, only the three genuinely changing intervals need a warp.
        assert b"3 interpolated" in result.stderr, result.stderr
        assert output.tell() == len(sequence)*2*out_width*out_height*3
        output.seek(0)
        hashes = [hashlib.sha256(output.read(out_width*out_height*3)).digest() for _ in range(len(sequence)*2)]
        for i in range(len(sequence)-1):
            if sequence[i] == sequence[i+1]:
                assert hashes[2*i] == hashes[2*i+1] == hashes[2*i+2], i
            else:
                assert hashes[2*i] != hashes[2*i+2], i
        assert hashes[-2] == hashes[-1]
    print("Exact held pictures reused every timestamp; isolated luma/chroma edits triggered motion processing.")


if __name__ == "__main__":
    for geometry in ((640, 480, 960, 720), (854, 480, 1280, 720), (1280, 720, 1920, 1080)):
        for mode in ("sdr10", "pq10", "hlg10"):
            args = command(*geometry, mode)
            subprocess.run([args[0], "--probe", *args[1:]], check=True)
    verify_cut()
    verify_moving_gradations()
    verify_chroma_siting()
    verify_exact_holds()
