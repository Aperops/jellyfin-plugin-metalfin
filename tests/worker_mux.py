"""CPU-only regression for progressive HEVC/AAC batches; needs Jellyfin FFmpeg."""
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import segment


def packet_info(path, fields, *args):
    probe = str(Path(segment.FFMPEG).with_name("ffprobe"))
    cmd = [probe, "-v", "error", *args, "-show_packets", "-show_entries", "packet=" + fields,
           "-of", "json", str(path)]
    return json.loads(subprocess.check_output(cmd))["packets"]


def make_fixture(root):
    # The synthetic source is only an A/V muxer test. The software encoder
    # generates the test bitstream once, outside the plugin or any GPU test.
    elementary = root / "video.hevc"
    options = ("pools=1:frame-threads=1:log-level=error:keyint=60:min-keyint=60:"
               "scenecut=0:bframes=0:repeat-headers=1:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:"
               "master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,50):max-cll=1000,400")
    ffmpeg = [segment.FFMPEG, "-nostdin", "-v", "error"]
    subprocess.run(ffmpeg + ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=60",
                   "-frames:v", "180", "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast",
                   "-x265-params", options, "-f", "hevc", str(elementary)], check=True)
    audio = root / "audio.m4a"
    subprocess.run(ffmpeg + ["-f", "lavfi", "-i", "sine=f=997:r=48000", "-t", "12",
                   "-c:a", "aac", "-b:a", "128k", str(audio)], check=True)
    raw = elementary.read_bytes()
    packets = packet_info(elementary, "pos,size", "-f", "hevc")
    samples = [raw[int(p["pos"]):int(p["pos"]) + int(p["size"])] for p in packets]
    assert len(samples) == 180
    return audio, elementary, samples


def encode_gated(cmd, samples, directory):
    # Suppress the last 55 frames until the muxer has closed TWO one-second
    # segments. Reading/publishing a batch only at EOF would deadlock here.
    release = threading.Event()
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as proc:
        def feed():
            try:
                proc.stdin.write(b"".join(samples[:125]))
                proc.stdin.flush()
                release.wait()
                proc.stdin.write(b"".join(samples[125:]))
            except BrokenPipeError:
                pass
            finally:
                proc.stdin.close()
        writer = threading.Thread(target=feed)
        writer.start()
        try:
            deadline = time.monotonic() + 4
            while not (directory / "2.ts").exists():
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise AssertionError("muxer withheld completed A/V segments until the end of the batch")
                time.sleep(.005)
        finally:
            release.set()
            writer.join(timeout=4)
            if writer.is_alive():
                proc.kill()
                writer.join()
        assert proc.wait(timeout=4) == 0


def test_case(root, source, elementary, samples, numerator, denominator, index):
    spec = dict(SourcePath=str(source), VideoMode="pq10", VideoIndex=0, AudioIndex=0,
                Width=320, Height=180, OutputWidth=320, OutputHeight=180, InputFpsNum=numerator // 2,
                InputFpsDen=denominator, OutputFpsNum=numerator, OutputFpsDen=denominator,
                SegmentFrames=60, DurationTicks=120000000, VideoBitrate=5000000)
    batch = segment.Window(spec, index, 3)
    target = root / f"{numerator}-{index}"
    target.mkdir()
    cmd = batch.encoder(target / "%d.ts", 3, copy_video=True)
    encode_gated(cmd, samples, target)

    # Original output-BSF arrangement is a reference for packet contents
    # and absolute timestamps, including FFmpeg's AAC warm-up and trimming.
    reference = target / "reference"
    reference.mkdir()
    old = cmd.copy()
    first_filter = old.index("-bsf:v")
    timestamp_filter = old[first_filter + 1]
    assert timestamp_filter.startswith("setts=") and first_filter < old.index("-i")
    del old[first_filter:first_filter + 2]
    old[old.index("-bsf:v") + 1] += "," + timestamp_filter
    old[-1] = str(reference / "%d.ts")
    subprocess.run(old, input=b"".join(samples), check=True)

    pipeline = segment.Pipeline()
    try:
        _, metadata = segment.inspect_color(batch.probe, elementary, 0, "pq10", pipeline)
        assert set(metadata) == {137, 144}
        for i in range(3):
            produced = target / f"{i}.ts"
            segment.verify(segment.Window(spec, index + i), produced, pipeline, metadata)
            fields = "stream_index,pts,dts,data_hash"
            packet_args = ("-show_data_hash", "sha256", "-f", "mpegts")
            assert packet_info(produced, fields, *packet_args) == packet_info(reference / f"{i}.ts", fields, *packet_args)
    finally:
        pipeline.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="hills-worker-mux-") as folder:
        root = Path(folder)
        inputs = make_fixture(root)
        for numerator, denominator in ((60, 1), (60000, 1001)):
            for seek_index in (0, 6):
                test_case(root, *inputs, numerator, denominator, seek_index)
    print("Passed progressive delivery, packet hash/PTS/DTS and source HDR checks for all four batches.")
