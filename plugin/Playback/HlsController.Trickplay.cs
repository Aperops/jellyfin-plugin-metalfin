using System.Data.Common;
using System.Globalization;
using System.Text;
using Jellyfin.Database.Implementations.Entities;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed partial class HlsController
{
    [HttpGet("Trickplay/{width:int}/tiles.m3u8"), HttpHead("Trickplay/{width:int}/tiles.m3u8")]
    public async Task<IActionResult> ImagePlaylist(string ticket, int width)
    {
        var rendition = await GetTrickplayRendition(ticket, width).ConfigureAwait(false);
        if (rendition is not { } found) return NotFound();

        var (session, info, _) = found;
        var duration = (decimal)session.TotalFrames * session.Request.OutputFrameRateDenominator / session.Request.OutputFrameRateNumerator;
        var interval = info.Interval / 1000m;
        var cellsPerSheet = (long)info.TileWidth * info.TileHeight;
        var sheetDuration = interval * cellsPerSheet;
        var previewDuration = Math.Min(duration, interval * info.ThumbnailCount);
        var playlist = new StringBuilder("#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-IMAGES-ONLY\n");
        playlist.Append(CultureInfo.InvariantCulture, $"#EXT-X-TARGETDURATION:{Math.Ceiling(Math.Min(sheetDuration, previewDuration))}\n");
        var index = 0;
        for (var start = 0m; start < previewDuration; start += sheetDuration)
        {
            playlist.Append(CultureInfo.InvariantCulture,
                $"#EXTINF:{Math.Min(sheetDuration, previewDuration - start):0.000000},\n#EXT-X-TILES:RESOLUTION={info.Width}x{info.Height},LAYOUT={info.TileWidth}x{info.TileHeight},DURATION={interval:0.###}\n{index}.jpg\n");
            index++;
        }

        return Content(playlist.Append("#EXT-X-ENDLIST\n").ToString(), "application/vnd.apple.mpegurl");
    }

    [HttpGet("Trickplay/{width:int}/{index:int}.jpg"), HttpHead("Trickplay/{width:int}/{index:int}.jpg")]
    public async Task<IActionResult> ImageTile(string ticket, int width, int index, CancellationToken ct)
    {
        if (index < 0) return NotFound();
        var rendition = await GetTrickplayRendition(ticket, width).ConfigureAwait(false);
        if (rendition is not { } found) return NotFound();
        var (session, info, directory) = found;
        var firstCell = (decimal)index * info.TileWidth * info.TileHeight;
        if (firstCell >= info.ThumbnailCount
            || firstCell * info.Interval * session.Request.OutputFrameRateNumerator
                >= (decimal)session.TotalFrames * session.Request.OutputFrameRateDenominator * 1000)
        {
            return NotFound();
        }

        if (directory is null)
        {
            if (HttpContext.Request.Method == "HEAD")
            {
                Response.ContentType = "image/jpeg";
                return Ok();
            }
            var bytes = await session.ThumbnailAsync(index, ct).ConfigureAwait(false);
            return bytes is not null && ReferenceEquals(store.Find(ticket), session)
                && access.GetTicketSource(session.Request, User) is not null ? File(bytes, "image/jpeg") : NotFound();
        }

        try
        {
            return File(System.IO.File.OpenRead(Path.Combine(directory, FormattableString.Invariant($"{index}.jpg"))), "image/jpeg");
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { return NotFound(); }
    }

    private async Task<(PlaybackSession Session, TrickplayInfo Info, string? Directory)?> GetTrickplayRendition(string ticket, int width)
    {
        var session = store.Find(ticket);
        if (width <= 0 || session is null || access.GetTicketSource(session.Request, User) is not { } source) return null;

        try
        {
            var renditions = await playlists.GetTrickplayRenditionsAsync(session, source).ConfigureAwait(false);
            foreach (var (info, directory) in renditions)
            {
                if (info.Width == width && ReferenceEquals(store.Find(ticket), session)
                    && access.GetTicketSource(session.Request, User) is not null) return (session, info, directory);
            }
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or DbException)
        {
            log.LogWarning("MetalFin trickplay metadata lookup failed ({Type}).", ex.GetType().Name);
        }

        return null;
    }
}
