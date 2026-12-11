using System.Data.Common;
using System.Globalization;
using System.Security.Claims;
using System.Text;
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Trickplay;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed class MasterPlaylistBuilder(
    SessionStore store,
    ITrickplayManager trickplay,
    ILibraryManager library,
    ThumbnailAccess access,
    ILogger<MasterPlaylistBuilder> log)
{
    internal async Task<string> BuildAsync(
        string ticket,
        PlaybackSession session,
        ClaimsPrincipal principal,
        bool includeTrickplay,
        string pathPrefix = "")
    {
        var playlist = session.MasterPlaylist(pathPrefix);
        if (!includeTrickplay || access.GetTicketSource(session.Request, principal) is not { } source)
        {
            return playlist;
        }

        try
        {
            var renditions = await GetTrickplayRenditionsAsync(session, source).ConfigureAwait(false);
            if (renditions.Count == 0 || !ReferenceEquals(store.Find(ticket), session)
                || access.GetTicketSource(session.Request, principal) is null)
            {
                return playlist;
            }

            var builder = new StringBuilder(playlist);
            foreach (var (info, _) in renditions)
            {
                builder.Append(CultureInfo.InvariantCulture,
                    $"#EXT-X-IMAGE-STREAM-INF:BANDWIDTH={Math.Max(1, info.Bandwidth)},RESOLUTION={info.Width}x{info.Height},CODECS=\"jpeg\",URI=\"{pathPrefix}Trickplay/{info.Width}/tiles.m3u8\"\n");
            }

            return builder.ToString();
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or DbException)
        {
            log.LogWarning("MetalFin trickplay metadata lookup failed ({Type}).", ex.GetType().Name);
            return playlist;
        }
    }

    internal async Task<List<(TrickplayInfo Info, string? Directory)>> GetTrickplayRenditionsAsync(PlaybackSession session, Video source)
    {
        var resolutions = await trickplay.GetTrickplayResolutions(source.Id).ConfigureAwait(false);
        if (resolutions.Count == 0)
            return [(PreviewMetadata.Create(source.Id, session.Request.RuntimeTicks, session.PreviewHeight), null)];

        var saveWithMedia = library.GetLibraryOptions(source).SaveTrickplayWithMedia;
        var result = new List<(TrickplayInfo, string?)>(resolutions.Count);
        foreach (var (_, info) in resolutions)
        {
            if (info is not { Width: > 0, Height: > 0, ThumbnailCount: > 0, TileWidth: > 0, TileHeight: > 0, Interval: >= 1000 })
            {
                continue;
            }

            var directory = trickplay.GetTrickplayDirectory(source, info.TileWidth, info.TileHeight, info.Width, saveWithMedia);
            if (File.Exists(Path.Combine(directory, "0.jpg"))) result.Add((info, directory));
        }

        if (result.Count == 0)
        {
            result.Add((PreviewMetadata.Create(source.Id, session.Request.RuntimeTicks, session.PreviewHeight), null));
        }

        return result;
    }
}
