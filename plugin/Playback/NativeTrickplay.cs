using Jellyfin.Api.Controllers;
using Jellyfin.Api.Extensions;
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
        if (version is null || !string.Equals(version.Path, path, StringComparison.Ordinal) || video is null || video.Rotation is not (null or 0)
            || EnhancePlaybackInfo.GetVideoMode(video) is not { } mode || EnhancePlaybackInfo.FindInputRate(video) is null
            || EnhancePlaybackInfo.GetDimensions(video) is not { } dimensions
            || (mode != "sdr8" && store.ThumbnailColorWasRejected(path, version.DateModified, video.Index, mode)))
            return null;

        return new PreviewSource(sourceId, path, video.Index, mode, runtime,
            PlaybackSession.GetPreviewHeight(dimensions.OutputWidth, dimensions.OutputHeight));
    }
}
