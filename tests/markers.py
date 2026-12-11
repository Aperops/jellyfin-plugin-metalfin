"""Generate synthetic SDR fixtures and measure actual flash/beep presentation timestamps."""
import json
import math
import re
import subprocess
from pathlib import Path

BIN = Path("/Applications/Jellyfin.app/Contents/MacOS")
FIXTURES = {"Clock720": ("1280x720", "30000/1001"), "Clock480": ("854x480", "25")}
DURATION = 67


def event(second):
    return second + 0.18 + ((7 * second + 3 * second * second) % 17) * 0.03


def encode_fixture(media, name, size, fps):
    """Use the same event expression for audio samples and each discrete input frame."""
    start = "0.18+mod(7*floor(t)+3*floor(t)*floor(t),17)*0.03"
    pulse = f"between(mod(t,1),{start},{start}+0.14)"
    path = media / (name + ".mp4")
    video = f"testsrc2=size={size}:rate={fps}"
    filters = ("drawbox=x=iw/4:y=ih/4:w=iw/2:h=ih/2:c=black:t=fill,"
               f"drawbox=x=iw/4:y=ih/4:w=iw/2:h=ih/2:c=white:t=fill:enable='{pulse}',setsar=1")
    audio = f"aevalsrc='0.45*sin(2*PI*1000*t)*{pulse}':s=48000"
    subprocess.run([str(BIN / "ffmpeg"), "-v", "error", "-nostdin", "-f", "lavfi", "-i", video,
                    "-f", "lavfi", "-i", audio, "-t", str(DURATION), "-vf", filters,
                    "-c:v", "libx264", "-threads:v", "3", "-preset", "ultrafast", "-crf", "28",
                    "-g", "60", "-pix_fmt", "yuv420p", "-color_primaries", "bt709",
                    "-color_trc", "bt709", "-colorspace", "bt709", "-c:a", "aac",
                    "-b:a", "96k", "-movflags", "+faststart", str(path)], check=True)


def inspect_streams(path):
    out = subprocess.check_output([str(BIN / "ffprobe"), "-v", "error", "-show_entries",
                                  "stream=index,codec_name,codec_type,width,height,avg_frame_rate,start_time,duration",
                                  "-of", "json", str(path)])
    return json.loads(out)["streams"]


def detect(path):
    """Detect transitions from decoded pixels/samples; retain original container PTS."""
    cmd = [str(BIN / "ffmpeg"), "-hide_banner", "-nostdin", "-copyts", "-i", str(path),
           "-map", "0:v:0", "-map", "0:a:0", "-vf",
           "crop=16:16,signalstats,metadata=print:key=lavfi.signalstats.YAVG",
           "-af", "silencedetect=noise=-32dB:d=0.045", "-f", "null", "-"]
    log = subprocess.run(cmd, capture_output=True, text=True, check=True).stderr
    video, audio, stamp, was_bright = [], [], None, None
    for line in log.splitlines():
        if "silence_end:" in line:
            audio.append(float(re.search(r"silence_end:\s*([\d.\-e+]+)", line)[1]))
        if "pts_time:" in line and "frame:" in line:
            stamp = float(re.search(r"pts_time:\s*([\d.\-e+]+)", line)[1])
        if "lavfi.signalstats.YAVG=" in line:
            bright = float(line.split("lavfi.signalstats.YAVG=")[1]) > 125
            if bright and was_bright is False:
                video.append(stamp)
            was_bright = bright
    return video, audio


def measure(path, begin, end, offset=0.0):
    """Report all complete fixture events inside one segment or file; error on skipped events."""
    video, audio = detect(path)
    if not video or not audio:
        raise ValueError(f"No complete flash or beep detected in {path.name}")
    rows = []
    for k in range(max(0, math.floor(begin)), min(DURATION, math.ceil(end))):
        expected = event(k)
        if not begin + 0.12 <= expected <= end - 0.22:
            continue
        target = expected + offset
        v = min(video, key=lambda t: abs(t - target))
        a = min(audio, key=lambda t: abs(t - target))
        rows.append(dict(expected=round(expected, 4), video=v, audio=a,
                         av_ms=round((v - a) * 1000, 2),
                         video_error_ms=round((v - target) * 1000, 2),
                         audio_error_ms=round((a - target) * 1000, 2)))
    return rows
