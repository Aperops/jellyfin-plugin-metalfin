using Jellyfin.Data.Enums;
using MediaBrowser.Model.Dlna;
using MediaBrowser.Model.Entities;

namespace Jellyfin.Plugin.MetalFin;

internal static class HillsAndroidProfile
{
    // Capture: Hills Android 1.11.0 offers HEVC over TS, with no separate codec
    // conditions. Match only this known client, and preserve its direct-play range.
    public static bool SupportsMain10(string? client, string? version, string userAgent, DeviceProfile profile,
        bool nativeDirectPlay, string mode)
    {
        if (!nativeDirectPlay || client != "Hills" || version != "1.11.0"
            || !userAgent.Contains("Hills", StringComparison.OrdinalIgnoreCase)
            || !userAgent.Contains("Android", StringComparison.OrdinalIgnoreCase)
            || mode is not ("sdr10" or "pq10" or "hlg10") || !string.IsNullOrEmpty(profile.Name)
            || profile.CodecProfiles is { Length: > 0 } || profile.ContainerProfiles is { Length: > 0 }
            || profile.DirectPlayProfiles is not { Length: 2 } direct || profile.TranscodingProfiles is not [var hls])
            return false;

        return direct.All(p => string.IsNullOrEmpty(p.Container) && string.IsNullOrEmpty(p.VideoCodec) && string.IsNullOrEmpty(p.AudioCodec))
            && direct.Count(p => p.Type == DlnaProfileType.Video) == 1 && direct.Count(p => p.Type == DlnaProfileType.Audio) == 1
            && hls.Type == DlnaProfileType.Video && hls.Context == EncodingContext.Streaming && hls.Protocol == MediaStreamProtocol.hls
            && hls.Container == "ts" && !hls.EnableMpegtsM2TsMode && hls.MinSegments == 1
            && hls.VideoCodec == "hevc,h264,h265,mpeg4" && hls.AudioCodec == "aac,mp3,wav,ac3,eac3,flac,opus";
    }
}
