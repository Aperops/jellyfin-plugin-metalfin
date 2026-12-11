"""Deterministic Main 10 sources, colour patches, flash/beep markers and fallback probes."""
import array
import json
import re
import struct
import subprocess
from pathlib import Path

from markers import BIN

# The eight successive grey codes expose loss of precision below one 8-bit step.
LUMA = (64, 100, 224, 400, 500, 501, 502, 503, 504, 505, 506, 507, 640, 800, 904, 940)
CB = (512, 512, 576, 640) + (512,) * 8 + (384, 448, 512, 512)
CR = (512, 512, 448, 384) + (512,) * 8 + (640, 576, 512, 512)
CASES = {
    "Grey10": (854, 480, "25", "bt709", "bt709", "bt709", "SDR"),
    "PQ10": (1280, 720, "24", "bt2020", "smpte2084", "bt2020nc", "HDR10"),
    "HLG10": (1280, 720, "30000/1001", "bt2020", "arib-std-b67", "bt2020nc", "HLG"),
    "PQTopLeft": (1280, 720, "24", "bt2020", "smpte2084", "bt2020nc", "HDR10"),
}
DURATION = 16
MASTER = "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50)"


def ffmpeg(*args, **kwargs):
    return subprocess.run([str(BIN / "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error",
                           "-y", *map(str, args)], check=True, **kwargs)


def probe(path):
    args = ["-select_streams", "v:0", "-read_intervals", "%+#8", "-show_streams", "-show_frames"]
    return json.loads(subprocess.check_output([str(BIN / "ffprobe"), "-v", "error", *args, "-of", "json", str(path)]))


def patch_width(width):
    return width // (2 * len(LUMA)) * 2


def make_source(media, name, config, duration=DURATION):
    width, height, fps, pri, trc, matrix, mode = config
    path = media / (name + ".mp4")
    bar = media.parent / (name + ".yuv")
    with bar.open("wb") as out:
        for sub, codes in ((1, LUMA), (2, CB), (2, CR)):
            row = array.array("H", [codes[min(x * sub // patch_width(width), 15)] for x in range(width // sub)])
            out.write(row.tobytes() * (64 // sub))
    start = "0.18+mod(7*floor(t)+3*floor(t)*floor(t),17)*0.03"
    pulse = f"between(mod(t,1),{start},{start}+0.14)"
    tags = f"setparams=range=tv:color_primaries={pri}:color_trc={trc}:colorspace={matrix}"
    filters = (f"[0:v]drawbox=x=iw/4:y=ih/4:w=iw/2:h=ih/2:c=black:t=fill,"
               f"drawbox=x=iw/4:y=ih/4:w=iw/2:h=ih/2:c=white:t=fill:enable='{pulse}',"
               f"format=yuv420p10le,crop=iw:ih-64:0:64,{tags}[base];[1:v]{tags}[chart];"
               f"[chart][base]vstack,setsar=1,{tags}[v]")
    params = "log-level=error:pools=2:frame-threads=2:bframes=0:keyint=24:scenecut=0:repeat-headers=1"
    params += f":colorprim={pri}:transfer={trc}:colormatrix={matrix}:range=limited"
    if mode == "HDR10":
        params += f":master-display={MASTER}:max-cll=1000,400"
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s={width}x{height}:r={fps}", "-stream_loop", "-1",
           "-f", "rawvideo", "-pixel_format", "yuv420p10le", "-video_size", f"{width}x64",
           "-framerate", fps, "-i", bar, "-f", "lavfi", "-i",
           f"aevalsrc='0.45*sin(2*PI*1000*t)*{pulse}':s=48000", "-filter_complex", filters,
           "-map", "[v]", "-map", "2:a", "-t", duration, "-c:v", "libx265", "-preset", "ultrafast",
           "-x265-params", params, "-crf", 8, "-pix_fmt", "yuv420p10le", "-color_range", "tv",
           "-colorspace", matrix, "-color_primaries", pri, "-color_trc", trc, "-c:a", "aac",
           "-b:a", "96k", "-tag:v", "hvc1", path)
    bar.unlink()


def dolby_container(source, dest):
    # Signal a profile 8.1 Dolby Vision stream in the sample entry. This fixture tests
    # negotiation of an identified DV container, not decoding a Dolby-authored RPU.
    data = bytearray(source.read_bytes())
    cursor, ancestors = 0, []
    for box in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd", b"hvc1"):
        pos = data.index(box, cursor) - 4
        size = struct.unpack_from(">I", data, pos)[0]
        ancestors.append((pos, size))
        cursor = pos + 8
    assert data.index(b"mdat") < ancestors[0][0]  # Appending to moov preserves chunk offsets.
    pos, size = ancestors[-1]
    record = bytes([1, 0, 16, (6 << 3) | 5, 0x10]) + bytes(19)
    box = struct.pack(">I4s", 8 + len(record), b"dvvC") + record
    data[pos+size:pos+size] = box
    for pos, size in ancestors:
        struct.pack_into(">I", data, pos, size + len(box))
    dest.write_bytes(data)


def dynamic_hdr(source, dest):
    # One-window SMPTE ST 2094-40, 1000-nit targeted display, no tone-mapping curve.
    fields = [(1, 8), (1, 2), (10_000_000, 27), (0, 1), (20_000, 17), (20_000, 17),
              (20_000, 17), (5_000, 17), (0, 4), (0, 10), (0, 1), (0, 1), (0, 1)]
    bits = "".join(f"{value:0{count}b}" for value, count in fields)
    padded = bits.ljust((len(bits) + 7) // 8 * 8, "0")
    t35 = bytes.fromhex("b5 00 3c 00 01 04") + int(padded, 2).to_bytes(len(padded)//8, "big")
    rbsp = bytes([4, len(t35)]) + t35 + b"\x80"
    escaped = re.sub(rb"\x00\x00(?=[\x00-\x03])", b"\x00\x00\x03", rbsp)
    prefix = b"\x00\x00\x01\x4e\x01" + escaped
    stream = ffmpeg("-i", source, "-t", "2", "-map", "0:v:0", "-c", "copy",
                    "-bsf:v", "hevc_mp4toannexb", "-f", "hevc", "-", stdout=subprocess.PIPE).stdout
    units = re.split(rb"(?=\x00\x00(?:\x00)?\x01)", stream)
    output = bytearray()
    for unit in units:
        match = re.match(rb"\x00\x00(?:\x00)?\x01(.)", unit, re.S)
        if match and (match[1][0] >> 1) <= 31:
            output.extend(prefix)
        output.extend(unit)
    ffmpeg("-f", "hevc", "-r", "24", "-i", "pipe:0", "-i", source, "-map", "0:v",
           "-map", "1:a:0", "-t", "2", "-c", "copy", "-tag:v", "hvc1", dest, input=output)


def generate(root):
    media = root / "media"
    media.mkdir(exist_ok=True)
    for name, config in CASES.items():
        if name != "PQTopLeft":
            make_source(media, name, config)
    source = media / "PQ10.mp4"
    ffmpeg("-i", source, "-map", "0", "-c", "copy", "-bsf:v",
           "hevc_metadata=chroma_sample_loc_type=2", "-tag:v", "hvc1", media / "PQTopLeft.mp4")
    dolby_container(source, media / "DvSignal.mp4")
    dynamic_hdr(source, media / "Plus10.mp4")
    assert any("DOVI" in s["side_data_type"] for s in probe(media/"DvSignal.mp4")["streams"][0]["side_data_list"])
    assert any("2094-40" in s["side_data_type"] for frame in probe(media/"Plus10.mp4")["frames"]
               for s in frame.get("side_data_list", []))
