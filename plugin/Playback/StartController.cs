using System.Security.Cryptography;
using Jellyfin.Api.Extensions;
using Jellyfin.Data;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Database.Implementations.Enums;
using MediaBrowser.Common.Extensions;
using MediaBrowser.Common.Net;
using MediaBrowser.Controller.Configuration;
using MediaBrowser.Controller.Devices;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Entities;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

[ApiController]
[Authorize]
[Route("MetalFin/start/{offerId}")]
[TypeFilter<StartupDeliveryTrace>]
[ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
public sealed class StartController(
    PlaybackOfferStore offers,
    SessionStore store,
    MasterPlaylistBuilder playlists,
    ThumbnailAccess access,
    IUserManager users,
    IDeviceManager devices,
    IMediaSourceManager mediaSources,
    INetworkManager network,
    IServerConfigurationManager server,
    ILogger<StartController> log) : ControllerBase
{
    [HttpGet("master.m3u8"), HttpHead("master.m3u8")]
    public async Task<IActionResult> Master(string offerId, [FromQuery] bool enableTrickplay = false, CancellationToken ct = default)
    {
        var offer = offers.Find(offerId);
        if (offer is null) return NotFound();

        var plan = offer.Request;
        var config = Plugin.Instance?.Configuration;
        if (config?.Enabled != true || User.Identity?.IsAuthenticated != true || User.GetIsApiKey()
            || User.GetUserId() != plan.UserId
            || !string.Equals(User.GetDeviceId(), plan.DeviceId, StringComparison.Ordinal)
            || !string.Equals(User.GetClient(), config.ClientName, StringComparison.OrdinalIgnoreCase)
            || (!string.IsNullOrEmpty(config.ClientVersion) && !string.Equals(User.GetVersion(), config.ClientVersion, StringComparison.Ordinal))
            || config.AllowedUserIds?.Contains(plan.UserId) != true
            || (config.AllowedDeviceIds is { Length: > 0 } && !config.AllowedDeviceIds.Contains(plan.DeviceId, StringComparer.Ordinal))
            || offer.Configuration != PlaybackOfferStore.SerializeConfig(config)
            || users.GetUserById(plan.UserId) is not { } user || user.HasPermission(PermissionKind.IsDisabled)
            || !devices.CanAccessDevice(user, plan.DeviceId)
            || !user.HasPermission(PermissionKind.EnableVideoPlaybackTranscoding)
            || (plan.AudioStreamIndex >= 0 && !user.HasPermission(PermissionKind.EnableAudioPlaybackTranscoding)))
        {
            return Forbid();
        }

        var remoteLimit = user.RemoteClientBitrateLimit ?? 0;
        if (remoteLimit <= 0) remoteLimit = server.Configuration.RemoteClientBitrateLimit;
        if (remoteLimit > 0 && remoteLimit < plan.RequiredBandwidth && !network.IsInLocalNetwork(HttpContext.GetNormalizedRemoteIP()))
        {
            return Forbid();
        }

        if (!Guid.TryParse(plan.MediaSourceId, out var sourceId)
            || access.GetPlayableItem(plan.ItemId, user) is not { } item
            || (sourceId == item.Id ? item : access.GetPlayableItem(sourceId, user)) is not { } version
            || !string.Equals(version.Path, plan.Path, StringComparison.Ordinal))
        {
            return NotFound();
        }

        try
        {
            var file = new FileInfo(plan.Path);
            if (!file.Exists || file.Length != offer.Length || file.LastWriteTimeUtc != offer.Modified)
            {
                return NotFound();
            }
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            return NotFound();
        }

        await offer.Gate.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            var ticket = offer.CurrentTicket;
            var session = store.Find(ticket);
            if (session is null)
            {
                if (!SourceMatchesPlan(item, user, plan))
                {
                    return NotFound();
                }

                var nextPlaySession = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(16));
                var nextPlan = plan with { PlaySessionId = nextPlaySession };
                ticket = await store.OpenAsync(nextPlan, ct).ConfigureAwait(false);
                if (ticket is null) return NotFound();
                session = store.Find(ticket);
                if (session is null) return NotFound();

                store.SetStopAlias(plan, nextPlaySession);
                offer.CurrentTicket = ticket;
                log.LogInformation("Reopened MetalFin playback session from authenticated offer");
            }

            var playlist = await playlists.BuildAsync(
                ticket, session, User, enableTrickplay || plan.EnableTrickplay, $"../../hls/{ticket}/")
                .ConfigureAwait(false);
            return Content(playlist, "application/vnd.apple.mpegurl");
        }
        finally
        {
            offer.Gate.Release();
        }
    }

    private bool SourceMatchesPlan(MediaBrowser.Controller.Entities.Video item, User user, EnhancementRequest plan)
    {
        var candidate = mediaSources.GetStaticMediaSources(item, true, user)
            .FirstOrDefault(source => string.Equals(source.Id, plan.MediaSourceId, StringComparison.OrdinalIgnoreCase));
        return candidate is not null
            && !candidate.IsRemote
            && !candidate.RequiresOpening
            && !candidate.RequiresClosing
            && string.Equals(candidate.Path, plan.Path, StringComparison.Ordinal)
            && candidate.RunTimeTicks == plan.RuntimeTicks
            && candidate.GetMediaStream(MediaStreamType.Video, plan.VideoStreamIndex) is not null
            && (plan.AudioStreamIndex < 0 || candidate.GetMediaStream(MediaStreamType.Audio, plan.AudioStreamIndex) is not null);
    }
}
