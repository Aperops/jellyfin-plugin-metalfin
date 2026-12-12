# Changelog

All notable changes to **MetalFin** are documented in this file.

## [0.5.1.1] - 2026-12-12

### Changed
- **Lightweight `160px` On-Demand Seek Previews**: Reduced on-demand Trickplay thumbnail width from `320px` to `160px` (`160x90` for 16:9, clamping max height to `320`, advertised preview bandwidth `64 kbps`) for faster JPEG decode/transfer and smoother scrubbing without affecting pre-generated database Trickplay sheets.

## [0.5.1.0] - 2026-12-12

### Added
- **Native-Resolution 1080p Frame Interpolation (`1920x1080 -> 1920x1080` at `59.94/60 fps`)**: Enabled progressive square-pixel `1080p` playback enhancement across `23.976/24/25/29.97/30 fps` (`sdr8`, `sdr8_to_sdr10`, `sdr8_to_pq10`, and native 10-bit `sdr10`/`pq10`/`hlg10`). Skips spatial upscaling (`MTLBlitCommandEncoder` for P010; zero-scale path for 8-bit SDR), and uses VideoToolbox bidirectional motion estimation + Metal NV12 optical-flow warp (`hills-p010.metal`) for non-2x 8-bit 1080p cadences (`23.976/24/25 fps`) to keep all 1080p modes above real-time speed.
- **Broad On-Demand Seek-Bar Previews (`NativeTrickplay`)**: Decoupled on-demand 320px JPEG seek preview eligibility from enhancement dimensions and input frame rates so eligible local videos lacking static Jellyfin Trickplay (including `1080p`, `59.94/60 fps`, `842x472`, `1440p`, 4K, untagged 10-bit SDR, anamorphic, and rotated streams) receive seek previews.

## [0.5.0.1] - 2026-12-11

### Fixed
- **macOS LaunchServices Process-Tree Crash**: Prevented silent server termination when seeking, reconnecting, or cancelling enhancement jobs on `Jellyfin.app` launched via macOS LaunchServices (`SID=1`). Isolated `worker/segment.py` into its own process group (`os.setpgid(0, 0)`) and replaced `.NET`'s `Process.Kill(entireProcessTree: true)` with direct macOS process-group termination (`ProcessTermination.cs` using `getpgid` / `proc_listchildpids` / `kill(-pgid, SIGKILL)`) across `PlaybackSession`, `Main10Preflight`, and `ThumbnailRenderer`.

## [0.5.0.0] - 2026-12-11

### Added
- **Opt-in 8-bit to 10-bit & BT.709 SDR to HDR10 Conversion**: Added `Enable8BitToMain10` (upgrades limited-range BT.709 8-bit SDR into P010 + HEVC Main 10) and `EnableSdrToHdr10` (maps verified limited-range progressive 4:2:0 BT.709 SDR to BT.2020/PQ HDR10 at ~203 cd/m² reference white via FFmpeg `zscale` without fabricating mastering/CLL metadata).
- **Authenticated Same-Page Replay Offer Endpoint**: Replaced one-shot `TranscodingUrl` with `/MetalFin/start/{offerId}/master.m3u8` bound to user, device, client, configuration snapshot, source length, and modification time, returning a fresh relative ticket (`../../hls/{ticket}/video.m3u8`) while keeping retired tickets at HTTP `404`.
- **Startup Delivery Diagnostics**: Added opt-in `EnableStartupDiagnostics` flag for correlating manifest and initial segment requests in server logs.

## [0.4.0.0] - 2026-12-10

### Added
- **P010 Static-Frame Reuse & Color-Matrix Alignment**: Reuses Metal upscaled P010 frames across identical consecutive input frames, aligns NV12 BT.709 color signaling for 8-bit pipelines, and supplies absolute frame timestamps from VideoToolbox directly into the MPEG-TS muxer.
- **Native Trickplay Preview Cache**: Caches on-demand 320px JPEG seek thumbnails per user/device/playback/file version/timestamp (bounded to 128 images / 4 MiB globally for direct-play relays and 48 images / 2 MiB per enhanced session).

## [0.3.0.0] - 2026-12-10

### Added
- **10-bit HEVC Main 10 Pipeline (Native HDR10 / HLG / SDR10)**: Added VideoToolbox hardware decode, bidirectional motion-compensated P010 interpolation, Metal edge-directed cubic upscaling (`hills-p010.metal`), and VideoToolbox HEVC Main 10 encoding preserving static Mastering Display / Content Light Level SEI metadata and chroma siting (`left` / `topleft`).
- **`VerifiedMain10Devices` Configuration**: Allows administrators to explicitly declare verified Main 10 / HDR10 / HLG device capabilities when client profiles omit them.

## [0.2.0.0] - 2026-12-10

### Added
- **On-Demand 60-Frame HLS Batching & Pre-Warm**: Replaced full-file pre-transcoding with bounded 1s/1.001s MPEG-TS segments generated on demand in batches of up to 3 segments, capped at 3 cached segments per session with automatic cleanup on playback stop or 3-minute idle timeout.

## [0.1.0.0] - 2026-12-10

### Added
- Initial Apple Silicon real-time 480p->720p and 720p->1080p VideoToolbox/MetalFX enhancement and frame interpolation prototype for Jellyfin 12.4.
