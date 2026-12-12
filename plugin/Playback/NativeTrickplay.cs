using System.Globalization;
using Jellyfin.Api.Controllers;
using Jellyfin.Api.Extensions;
using Jellyfin.Data.Enums;
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Session;
using MediaBrowser.Controller.Trickplay;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed class NativeTrickplay(SessionStore store, ThumbnailAccess access, ITrickplayManager trickplay,
    IMediaSourceManager mediaSources, ISessionManager sessions) : IAsyncActionFilter
{
    private sealed record PreviewSource(Guid Id, string Path, int Stream, string Mode, long Runtime, int Height);

    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var executed = await next().ConfigureAwait(false);
        if (!OperatingSystem.IsMacOS() || executed.Exception is not null
            || context.ActionDescriptor is not ControllerActionDescriptor action)
        {
            return;
        }

        var controller = action.ControllerTypeInfo.AsType();
        var name = action.MethodInfo.Name;
        var details = controller == typeof(UserLibraryController)
            && name is nameof(UserLibraryController.GetItem) or nameof(UserLibraryController.GetItemLegacy);
        var tile = controller == typeof(TrickplayController) && name == nameof(TrickplayController.GetTrickplayTileImage);
        // Jellyfin has already authenticated existing tiles and applies its own file cache and headers.
        if (tile && (!HttpMethods.IsGet(context.HttpContext.Request.Method) || executed.Result is not StatusCodeResult { StatusCode: 404 }))
            return;

        if ((!details && !tile) || access.GetAllowedHillsUser(context.HttpContext.User, out var deviceId) is not { } user
            || (context.ActionArguments.TryGetValue("userId", out var requested) && requested is Guid requestedUser && requestedUser != user.Id))
        {
            return;
        }

        if (details && executed.Result is ObjectResult { Value: BaseItemDto dto, StatusCode: null or 200 }
            && access.GetPlayableItem(dto.Id, user) is { } item)
        {
            foreach (var source in dto.MediaSources ?? [])
            {
                if (dto.Trickplay?.ContainsKey(source.Id) == true || GetPreviewSource(source, item, user) is not { } preview)
                {
                    continue;
                }

                var info = PreviewMetadata.Create(preview.Id, preview.Runtime, preview.Height);
                dto.Trickplay ??= [];
                dto.Trickplay[source.Id] = new Dictionary<int, TrickplayInfoDto> { [info.Width] = new(info) };
                context.HttpContext.Response.Headers.CacheControl = "private, no-store";
            }

            return;
        }

        if (!tile || !context.ActionArguments.TryGetValue("itemId", out var itemArgument) || itemArgument is not Guid itemId
            || !context.ActionArguments.TryGetValue("width", out var width) || width is not PlaybackSession.PreviewWidth
            || !context.ActionArguments.TryGetValue("index", out var indexArgument) || indexArgument is not int index || index < 0)
        {
            return;
        }

        var mediaSourceId = context.ActionArguments.TryGetValue("mediaSourceId", out var sourceArgument)
            && sourceArgument is Guid alternate ? alternate : itemId;
        var principal = context.HttpContext.User;
        var client = principal.GetClient();
        var enhancement = store.FindForThumbnails(user.Id, deviceId, itemId, mediaSourceId);
        var live = enhancement is null ? FindLive(user.Id, deviceId, client, itemId, mediaSourceId) : null;
        var playing = live?.NowPlayingItem;
        if ((enhancement is null && playing is null)
            || (await trickplay.GetTrickplayResolutions(mediaSourceId).ConfigureAwait(false)).Count != 0)
        {
            return;
        }

        var ct = context.HttpContext.RequestAborted;
        byte[]? bytes;
        if (enhancement is not null)
        {
            if (access.GetSource(enhancement.Request, user) is null) return;
            bytes = await enhancement.ThumbnailAsync(index, ct).ConfigureAwait(false);
            if (bytes is null || !ReferenceEquals(enhancement, store.FindForThumbnails(user.Id, deviceId, itemId, mediaSourceId))
                || access.GetAllowedHillsUser(principal, out _) is not { } current || access.GetSource(enhancement.Request, current) is null)
                return;
        }
        else
        {
            if (live is null || playing is null || GetActivePreviewSource(itemId, mediaSourceId, user) is not { } preview) return;
            var playback = new NativeThumbnailCache.Playback(live.Id, user.Id, deviceId, itemId, mediaSourceId, playing);
            bytes = await store.RenderNativeThumbnailAsync(playback, preview.Path, preview.Stream, preview.Mode,
                preview.Height, preview.Runtime, index, ct).ConfigureAwait(false);
            if (bytes is null || !ReferenceEquals(live, FindLive(user.Id, deviceId, client, itemId, mediaSourceId))
                || !ReferenceEquals(playing, live?.NowPlayingItem)
                || access.GetAllowedHillsUser(principal, out _) is not { } current
                || GetActivePreviewSource(itemId, mediaSourceId, current) != preview)
                return;
        }

        context.HttpContext.Response.Headers.CacheControl = "private, no-store";
        executed.Result = new FileContentResult(bytes, "image/jpeg");
    }

    private SessionInfo? FindLive(Guid userId, string deviceId, string? client, Guid itemId, Guid sourceId)
    {
        var cutoff = DateTime.UtcNow.AddMinutes(-5);
        return sessions.Sessions.FirstOrDefault(session => session.UserId == userId && session.DeviceId == deviceId
            && string.Equals(session.Client, client, StringComparison.OrdinalIgnoreCase)
            && session.LastPlaybackCheckIn >= cutoff && session.NowPlayingItem?.Id == itemId
            && string.IsNullOrEmpty(session.PlayState?.LiveStreamId)
            && Guid.TryParse(session.PlayState?.MediaSourceId, out var selectedSource) && selectedSource == sourceId);
    }

    private PreviewSource? GetActivePreviewSource(Guid itemId, Guid sourceId, User user)
    {
        if (access.GetPlayableItem(itemId, user) is not { } item) return null;
        var source = mediaSources.GetStaticMediaSources(item, true, user)
            .FirstOrDefault(candidate => Guid.TryParse(candidate.Id, out var id) && id == sourceId);
        return source is null ? null : GetPreviewSource(source, item, user);
    }

    private PreviewSource? GetPreviewSource(MediaSourceInfo source, Video item, User user)
    {
        if (source.RunTimeTicks is not { } runtime || runtime <= 0 || runtime > TimeSpan.FromDays(2).Ticks
            || source.Protocol != MediaProtocol.File || source.IsRemote || source.RequiresOpening || source.RequiresClosing
            || source.Path is not { Length: > 0 } path || !Path.IsPathFullyQualified(path)
            || string.Equals(Path.GetExtension(path), ".strm", StringComparison.OrdinalIgnoreCase)
            || !Guid.TryParse(source.Id, out var sourceId))
            return null;

        var version = sourceId == item.Id ? item : access.GetPlayableItem(sourceId, user);
        var video = source.MediaStreams.FirstOrDefault(stream => stream.Type == MediaStreamType.Video && !stream.IsExternal);
        if (version is null || !string.Equals(version.Path, path, StringComparison.Ordinal)
            || video is not { Width: > 0 and var width, Height: > 0 and var height }
            || (long)width * height > 16_777_216
            || (video.Rotation ?? 0) % 90 != 0
            || GetPreviewMode(video) is not { } mode
            || (mode != "sdr8" && store.ThumbnailColorWasRejected(path, version.DateModified, video.Index, mode)))
            return null;

        double displayWidth = width;
        double displayHeight = height;
        if (video.IsAnamorphic == true && TryParseAspectRatio(video.AspectRatio, out var ratio))
            displayWidth = displayHeight * ratio;
        if (Math.Abs(video.Rotation ?? 0) % 180 == 90)
            (displayWidth, displayHeight) = (displayHeight, displayWidth);

        return new PreviewSource(sourceId, path, video.Index, mode, runtime,
            PlaybackSession.GetPreviewHeight(displayWidth, displayHeight));
    }

    private static string? GetPreviewMode(MediaStream video)
    {
        if (EnhancePlaybackInfo.GetVideoMode(video) is { } exact)
            return exact;

        if (video.DvProfile.HasValue || video.DvVersionMajor.HasValue || video.RpuPresentFlag == 1
            || video.ElPresentFlag == 1 || video.Hdr10PlusPresentFlag == true)
            return null;

        if (video.VideoRangeType is VideoRangeType.SDR or VideoRangeType.Unknown
            && video.ColorTransfer is not ("smpte2084" or "arib-std-b67"))
            return "sdr8";

        return null;
    }

    private static bool TryParseAspectRatio(string? text, out double ratio)
    {
        ratio = 0;
        if (string.IsNullOrWhiteSpace(text)) return false;
        var colon = text.IndexOf(':', StringComparison.Ordinal);
        if (colon > 0)
        {
            if (double.TryParse(text.AsSpan(0, colon), NumberStyles.Float, CultureInfo.InvariantCulture, out var num)
                && double.TryParse(text.AsSpan(colon + 1), NumberStyles.Float, CultureInfo.InvariantCulture, out var den)
                && den > 0)
            {
                ratio = num / den;
                return ratio is > 0.1 and < 10.0;
            }
            return false;
        }

        return double.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out ratio)
            && ratio is > 0.1 and < 10.0;
    }
}
