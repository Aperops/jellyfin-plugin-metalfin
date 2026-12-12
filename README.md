# MetalFin

[English](README.md) | [简体中文](README.zh-CN.md)

**MetalFin** is an on-demand, server-side **Jellyfin 12.4+** enhancement plugin built exclusively for **Apple Silicon Macs**. It intercepts eligible 480p, 720p, and 1080p playback requests and delivers real-time **Metal / MetalFX upscaling**, **60/59.94 fps motion-compensated frame interpolation**, **10-bit HEVC Main 10** encoding, optional **BT.709 SDR → BT.2020/PQ HDR10** tone-up mapping, and **on-demand trickplay seek previews** for all eligible local library videos—with zero full-file pre-transcoding disk bloat.

---

## Key Features

- **Real-Time Spatial Upscaling & 1080p Passthrough Interpolation**:
  - `480p` (`<= 854×480` or anamorphic `704/720×480` 4:3 / 16:9) → `720p` (`1280×720` widescreen / `960×720` 4:3) via Apple VideoToolbox Low-Latency Super-Resolution (with MetalFX spatial scaling fallback) or Metal edge-directed cubic upscaling (`hills-p010.metal`) for 10-bit P010 streams.
  - `720p` (`<= 1280×720`) → `1080p` (`1920×1080`).
  - `1080p` (`<= 1920×1080` progressive) → `1080p` (native-resolution 60/59.94 fps frame interpolation without spatial upscaling; non-2x 8-bit cadences use VideoToolbox motion estimation + Metal NV12 optical-flow warp).
- **Motion-Compensated Frame Interpolation (24/25/30 → 60 fps)**:
  - `23.976` / `29.97` fps → `59.94` fps (`60000/1001`).
  - `24` / `25` / `30` fps → `60` fps (`60/1`).
  - Hardware bidirectional optical-flow motion estimation via VideoToolbox (`VTFrameRateConversion`).
- **10-bit Main 10 & Optional BT.709 SDR → HDR10**:
  - Preserves native 10-bit `BT.709 SDR10`, `BT.2020 PQ (HDR10)` (including static Mastering Display & Content Light Level SEI metadata), and `BT.2020 HLG`.
  - `Enable8BitToMain10`: Upgrades verified limited-range progressive 4:2:0 BT.709 8-bit SDR into P010 + HEVC Main 10 SDR.
  - `EnableSdrToHdr10`: Maps verified limited-range progressive 4:2:0 BT.709 SDR (8-bit or 10-bit) to `BT.2020 / ST 2084 (PQ)` at ~203 cd/m² reference white using FFmpeg `zscale` (`npl=203`) without fabricating mastering/CLL metadata.
- **Zero Pre-Transcoding & Instant Seek / Replay**:
  - Generates bounded 60-frame (~1s / 1.001s) MPEG-TS segments on demand in batches of up to 3 segments, capped at **3 cached segments per session** under `<JellyfinCacheDir>/metalfin-v1`.
  - Authenticated same-page replay offer endpoint (`/MetalFin/start/{offerId}/master.m3u8`) mints fresh HLS tickets without triggering stale-URL retry delays, while retired tickets immediately return `404` and cancel encoding tasks.
  - On-demand 160px JPEG seek thumbnails (1 per 10s interval) for any eligible local non-`.strm` stream lacking pre-generated trickplay sheets (including `1080p`, `59.94/60 fps`, `1440p`, 4K, rotated, and non-standard aspect streams, up to 16.7M pixels, excluding Dolby Vision / HDR10+).
- **Safe Native Fallback**:
  - Automatically falls back to Jellyfin's standard playback path for Dolby Vision, HDR10+, interlaced video, unsupported resolutions/frame rates, inconsistent color metadata, active subtitles, or clients requiring fMP4.

---

## Requirements

| Component | Requirement |
| --- | --- |
| **Hardware** | Apple Silicon Mac (M1 / M2 / M3 / M4, `arm64`) |
| **OS** | macOS 26.0+ (uses macOS VideoToolbox Low-Latency Super-Resolution & Frame Rate Conversion APIs; verified on macOS 27.0.1 / Apple M4) |
| **Server** | Jellyfin Server **12.4.0+** (`/Applications/Jellyfin.app` with bundled `ffmpeg` / `ffprobe`) |
| **Client** | Hills Android `1.11.0+` out of the box, or any HLS MPEG-TS client declaring HEVC Main 10 / HDR10 capabilities (or configured via `VerifiedMain10Devices`) |

---

## Installation

### Option 1: Jellyfin Plugin Repository (1-Click Install)

1. Open **Jellyfin Dashboard → Plugins → Repositories** (or **My Plugins → Manage Repositories**).
2. Click **Add** (`+`) and enter:
   - **Repository Name**: `MetalFin`
   - **Repository URL**:
     ```
     https://raw.githubusercontent.com/Aperops/jellyfin-plugin-metalfin/main/manifest.json
     ```
3. Go to **Catalog**, find **MetalFin** under **General**, and click **Install** (`0.5.1.1`).
4. Restart **Jellyfin.app**.

### Option 2: Manual ZIP Installation

1. Download `MetalFin-0.5.1.1-macos-arm64.zip` from [GitHub Releases](https://github.com/Aperops/jellyfin-plugin-metalfin/releases).
2. Extract the archive into your Jellyfin plugins folder:
   ```sh
   mkdir -p "$HOME/Library/Application Support/jellyfin/plugins/MetalFin_0.5.1.1"
   unzip MetalFin-0.5.1.1-macos-arm64.zip -d "$HOME/Library/Application Support/jellyfin/plugins/MetalFin_0.5.1.1"
   ```
3. Confirm `native/jellyfin-metalfin-vt` is executable (`chmod +x`), then restart **Jellyfin.app**.

---

## Configuration

Edit `<JellyfinConfigDir>/plugins/configurations/Jellyfin.Plugin.MetalFin.xml` (typically `~/Library/Application Support/jellyfin/plugins/configurations/Jellyfin.Plugin.MetalFin.xml`) and restart Jellyfin after saving.

### Full XML Reference

```xml
<?xml version="1.0" encoding="utf-8"?>
<PluginConfiguration xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                     xmlns:xsd="http://www.w3.org/2001/XMLSchema">
  <!-- Master switch -->
  <Enabled>true</Enabled>

  <!-- Upgrade limited-range BT.709 8-bit SDR to 10-bit HEVC Main 10 SDR -->
  <Enable8BitToMain10>true</Enable8BitToMain10>

  <!-- Convert verified limited-range BT.709 SDR to BT.2020 PQ HDR10 (~203 cd/m²) -->
  <!-- Prioritized over Enable8BitToMain10 when both are enabled -->
  <EnableSdrToHdr10>false</EnableSdrToHdr10>

  <!-- Temporary verbose startup delivery correlation logs (keep false normally) -->
  <EnableStartupDiagnostics>false</EnableStartupDiagnostics>

  <!-- Required: Jellyfin user GUIDs allowed to use enhancement -->
  <AllowedUserIds>
    <guid>00000000-0000-0000-0000-000000000000</guid>
  </AllowedUserIds>

  <!-- Optional: restrict to specific DeviceIds (empty = all devices of allowed users) -->
  <AllowedDeviceIds />

  <!-- Optional: explicit Main 10 / HDR10 / HLG overrides for verified client devices -->
  <VerifiedMain10Devices>
    <!--
    <VerifiedMain10Device>
      <DeviceId>your-verified-device-id</DeviceId>
      <ClientVersion>1.11.0</ClientVersion>
      <Sdr10>true</Sdr10>
      <Hdr10>true</Hdr10>
      <Hlg>true</Hlg>
    </VerifiedMain10Device>
    -->
  </VerifiedMain10Devices>

  <!-- Client matching (matched against Jellyfin Authorization header Client & Version) -->
  <ClientName>Hills</ClientName>
  <ClientVersion></ClientVersion>

  <!-- Target HEVC/H.264 video bitrates (bps) -->
  <VideoBitrate480To720>3000000</VideoBitrate480To720>
  <VideoBitrate720To1080>5000000</VideoBitrate720To1080>
</PluginConfiguration>
```

> [!TIP]
> **About `VerifiedMain10Devices`**: Some clients (including certain builds of Hills Android) support HEVC Main 10 and HDR10 over HLS MPEG-TS in practice, even though their reported `DeviceProfile` omits explicit `Main 10` or `HDR10` conditions. Add an entry to `VerifiedMain10Devices` only after confirming your device + app version + display properly renders those modes.

---

## Verified Benchmarks (Apple Silicon M4)

Measured on an **Apple M4** (`macOS 27.0.1`, `Jellyfin 12.4.0`) with hardware VideoToolbox + Metal:

| Pipeline Mode | Cold First Segment (`0.ts` HTTP) | Sustained Throughput (Loopback) |
| --- | ---: | ---: |
| `480p SDR8 → 720p60` (H.264 High) | 0.643 s | **2.70×** real-time |
| `720p SDR8 → 1080p59.94` (H.264 High) | 0.641 s | **2.47×** real-time |
| `480p SDR10 → 720p60` (HEVC Main 10) | 0.537 s | **3.25×** real-time |
| `720p HDR10 → 1080p59.94` (HEVC Main 10 PQ) | 0.697 s | **2.02×** real-time |
| `720p HLG → 1080p59.94` (HEVC Main 10 HLG) | 0.718 s | **2.06×** real-time |
| `720p29.97 BT.709 → 1080p59.94 PQ` (`EnableSdrToHdr10`) | ~0.503 s pipeline | **1.98×** real-time (21.02s in 11.00s) |

- **Color Accuracy (`EnableSdrToHdr10`)**: Max 10-bit code deviation `<= 2` across 16 calibrated color/grayscale patches; reference white decodes to PQ code `573` (`203.70 cd/m²`).
- **A/V Sync**: Maximum measured flash/beep sync deviation `<= 39.98 ms` (SDR8) and `<= 23.31 ms` (10-bit).
- **Same-Page Replay**: Eliminates the ~2.3 s stale-URL retry wait on re-playback (~66%–72% faster startup on real client replay).

---

## Build from Source & Test

### Prerequisites
- macOS 26+ SDK with Xcode Command Line Tools (`xcrun --sdk macosx clang`)
- `.NET 10 SDK` (`dotnet` in `PATH`, or set `DOTNET=/path/to/dotnet`)
- `/Applications/Jellyfin.app` (Jellyfin 12.4+)
- System `python3`

### Build Plugin Package

```sh
sh build.sh /private/tmp/plugin-stage
```

All four deliverables (`Jellyfin.Plugin.MetalFin.dll`, `meta.json`, `worker/segment.py`, `native/jellyfin-metalfin-vt`) are staged into `/private/tmp/plugin-stage`.

### Run Offline Conversion & Isolated E2E Tests

```sh
# 1. Offline SDR->Main10 / SDR->PQ calibration & validation (CPU chart test)
python3 worker/test-sdr-conversion.py
# Optional: also run local hardware VideoToolbox/Metal segment tests
python3 worker/test-sdr-conversion.py --hardware

# 2. Isolated disposable Jellyfin 12.4 E2E suite (never touches production config)
r=$(mktemp -d /private/tmp/jf-hills-e2e.XXXXXXXX)
python3 tests/isolated_server.py "$r" --fixtures-only
sh build.sh "$r/data/plugins/MetalFin_0.5.0.1"
python3 tests/isolated_server.py "$r"
# In a second terminal:
python3 tests/playback_e2e.py "$r" --segment-seconds 1
python3 tests/replay_reopen_e2e.py "$r"
```

---

## Troubleshooting

- **Enhancement not triggering?**
  - Verify `Enabled` is `true`, your user GUID is listed in `AllowedUserIds`, and `ClientName` matches your client (`Hills` by default).
  - Ensure **no subtitles** are selected/defaulted (`SubtitleStreamIndex`), the video is progressive `480p` or `720p` at `23.976/24/25/29.97/30` fps, and the client's streaming bitrate limit covers `BandwidthFor(VideoBitrate, audio)` (at least ~4 Mbps for 720p, ~6.3 Mbps for 1080p).
- **SDR → HDR10 (`EnableSdrToHdr10`) falls back to SDR?**
  - Confirm the source explicitly signals limited-range progressive `4:2:0` `BT.709` (`color_primaries=bt709`, `color_trc=bt709`, `colorspace=bt709`, `color_range=tv`). Sources missing explicit color tags fall back safely.
  - Ensure your client device declares `HDR10` or has `Hdr10=true` in `VerifiedMain10Devices`.
- **Where are logs?**
  - Look for `Prepared MetalFin enhancement` and `Serving first verified MetalFin segment` in Jellyfin's server logs. Set `EnableStartupDiagnostics` to `true` temporarily to correlate manifest and initial segment requests.

---

## License

Released under the [GNU General Public License v3.0](LICENSE).
