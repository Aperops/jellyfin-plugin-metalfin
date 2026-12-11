using Jellyfin.Data.Enums;
using MediaBrowser.Model.Entities;

namespace Jellyfin.Plugin.MetalFin;

internal readonly record struct Rendition(string Mode, string SourceMode, string OutputMode)
{
    public VideoRangeType OutputRange => OutputMode switch
    {
        "pq10" => VideoRangeType.HDR10,
        "hlg10" => VideoRangeType.HLG,
        _ => VideoRangeType.SDR
    };

    public static Rendition FromMode(string mode) => mode switch
    {
        "sdr8_to_sdr10" => new(mode, "sdr8", "sdr10"),
        "sdr8_to_pq10" => new(mode, "sdr8", "pq10"),
        "sdr10_to_pq10" => new(mode, "sdr10", "pq10"),
        _ => new(mode, mode, mode)
    };

    public static IEnumerable<Rendition> Candidates(MediaStream video, string sourceMode, PluginConfiguration config, bool isHills)
    {
        // Jellyfin sometimes omits ColorRange. The worker must positively verify limited
        // range and the remaining source metadata before a conversion ticket can open.
        if (isHills && sourceMode is "sdr8" or "sdr10" && video.PixelFormat != "yuvj420p"
            && video.ColorRange is null or "" or "tv" && video.ColorPrimaries == "bt709"
            && video.ColorTransfer == "bt709" && video.ColorSpace == "bt709")
        {
            if (config.EnableSdrToHdr10)
                yield return FromMode(sourceMode == "sdr8" ? "sdr8_to_pq10" : "sdr10_to_pq10");
            if (sourceMode == "sdr8" && config.Enable8BitToMain10)
                yield return FromMode("sdr8_to_sdr10");
        }
        yield return FromMode(sourceMode);
    }
}
