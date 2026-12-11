using System.Security.Claims;
using Jellyfin.Api.Extensions;
using Jellyfin.Data;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Controller.Devices;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Library;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed class ThumbnailAccess(IUserManager users, ILibraryManager library, IDeviceManager devices)
{
    private static readonly Version FirstHillsTrickplayVersion = new(1, 8);

    internal User? GetAllowedHillsUser(ClaimsPrincipal principal, out string deviceId)
    {
        deviceId = principal.GetDeviceId() ?? string.Empty;
        var configuration = Plugin.Instance?.Configuration;
        if (principal.Identity?.IsAuthenticated != true || principal.GetIsApiKey()
            || !string.Equals(principal.GetClient(), configuration?.ClientName, StringComparison.OrdinalIgnoreCase)
            || !Version.TryParse(principal.GetVersion(), out var version) || version < FirstHillsTrickplayVersion
            || (configuration?.ClientVersion is { Length: > 0 } expectedVersion
                && !string.Equals(principal.GetVersion(), expectedVersion, StringComparison.Ordinal)))
        {
            return null;
        }

        return GetAllowedUser(principal.GetUserId(), deviceId);
    }

    internal Video? GetTicketSource(EnhancementRequest request, ClaimsPrincipal principal)
    {
        if (principal.Identity?.IsAuthenticated == true && principal.GetUserId() != request.UserId)
        {
            return null;
        }

        var user = GetAllowedUser(request.UserId, request.DeviceId);
        return user is null ? null : GetSource(request, user);
    }

    internal Video? GetSource(EnhancementRequest request, User user)
    {
        if (request.UserId != user.Id || !Guid.TryParse(request.MediaSourceId, out var sourceId)
            || GetPlayableItem(request.ItemId, user) is not { } item)
        {
            return null;
        }

        var source = item.Id == sourceId ? item : GetPlayableItem(sourceId, user);
        return string.Equals(source?.Path, request.Path, StringComparison.Ordinal) ? source : null;
    }

    internal Video? GetPlayableItem(Guid id, User user)
    {
        var video = library.GetItemById<Video>(id, user);
        return video is not null && video.GetPlayAccess(user) == PlayAccess.Full && video.IsVisible(user, false) ? video : null;
    }

    private User? GetAllowedUser(Guid userId, string deviceId)
    {
        var configuration = Plugin.Instance?.Configuration;
        if (configuration?.Enabled != true || userId == Guid.Empty || string.IsNullOrWhiteSpace(deviceId)
            || configuration.AllowedUserIds?.Contains(userId) != true
            || (configuration.AllowedDeviceIds is { Length: > 0 } allowed && !allowed.Contains(deviceId, StringComparer.Ordinal))
            || users.GetUserById(userId) is not { } user || user.HasPermission(PermissionKind.IsDisabled)
            || !user.HasPermission(PermissionKind.EnableVideoPlaybackTranscoding) || !devices.CanAccessDevice(user, deviceId))
        {
            return null;
        }

        return user;
    }
}
