using Jellyfin.Database.Implementations.Entities;

namespace Jellyfin.Plugin.MetalFin.Playback;

internal static class PreviewMetadata
{
    internal static TrickplayInfo Create(Guid sourceId, long runtimeTicks, int height)
    {
        const long IntervalTicks = PlaybackSession.ThumbnailIntervalMilliseconds * TimeSpan.TicksPerMillisecond;
        return new TrickplayInfo
        {
            ItemId = sourceId,
            Width = PlaybackSession.PreviewWidth,
            Height = height,
            TileWidth = 1,
            TileHeight = 1,
            Interval = PlaybackSession.ThumbnailIntervalMilliseconds,
            ThumbnailCount = checked((int)((runtimeTicks + IntervalTicks - 1) / IntervalTicks)),
            Bandwidth = 128_000
        };
    }
}
