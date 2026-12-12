using System.Globalization;
using Jellyfin.Api.Controllers;
using Jellyfin.Api.Extensions;
using Jellyfin.Api.Models.MediaInfoDtos;
using Jellyfin.Data;
using Jellyfin.Data.Enums;
using Jellyfin.Database.Implementations.Entities;
using Jellyfin.Database.Implementations.Enums;
using Jellyfin.Plugin.MetalFin.Playback;
using MediaBrowser.Common.Extensions;
using MediaBrowser.Common.Net;
using MediaBrowser.Controller.Configuration;
using MediaBrowser.Controller.Devices;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Dlna;
using MediaBrowser.Model.Dto;
using MediaBrowser.Model.Entities;
using MediaBrowser.Model.Library;
using MediaBrowser.Model.MediaInfo;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;

namespace Jellyfin.Plugin.MetalFin;

public sealed class EnhancePlaybackInfo(
    SessionStore sessions,
    PlaybackOfferStore offers,
    IDeviceManager devices,
    IUserManager users,
    ILibraryManager library,
    INetworkManager network,
    IServerConfigurationManager server) : IAsyncActionFilter
{
    private const int AudioSampleRate = 48_000;
    private static readonly (int Numerator, int Denominator)[] InputRates =
        [(24000, 1001), (24, 1), (25, 1), (30000, 1001), (30, 1)];

    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        var executed = await next().ConfigureAwait(false);
        if (executed.Exception is not null
            || executed.Result is not ObjectResult { Value: PlaybackInfoResponse playback, StatusCode: null or 200 }
            || playback.ErrorCode is not null
            || string.IsNullOrWhiteSpace(playback.PlaySessionId)
            || context.ActionDescriptor is not ControllerActionDescriptor action
            || action.ControllerTypeInfo.AsType() != typeof(MediaInfoController)
            || action.MethodInfo.Name is not (nameof(MediaInfoController.GetPlaybackInfo) or nameof(MediaInfoController.GetPostedPlaybackInfo)))
        {
            return;
        }

        var http = context.HttpContext;
        var principal = http.User;
        var configuration = Plugin.Instance?.Configuration;
        if (configuration?.Enabled != true
            || principal.Identity?.IsAuthenticated != true
            || principal.GetIsApiKey()
            || string.IsNullOrWhiteSpace(configuration.ClientName)
            || !string.Equals(principal.GetClient(), configuration.ClientName, StringComparison.OrdinalIgnoreCase)
            || (!string.IsNullOrWhiteSpace(configuration.ClientVersion)
                && !string.Equals(principal.GetVersion(), configuration.ClientVersion, StringComparison.Ordinal)))
        {
            return;
        }

        var userId = principal.GetUserId();
        var deviceId = principal.GetDeviceId();
        var dto = Argument<PlaybackInfoDto>(context, "playbackInfoDto");
        var requestedUser = Argument<Guid?>(context, "userId") ?? dto?.UserId;
        var itemId = Argument<Guid>(context, "itemId");
        if (userId == Guid.Empty
            || (requestedUser.HasValue && requestedUser != userId)
            || configuration.AllowedUserIds?.Contains(userId) != true
            || string.IsNullOrWhiteSpace(deviceId)
            || (configuration.AllowedDeviceIds is { Length: > 0 } && !configuration.AllowedDeviceIds.Contains(deviceId, StringComparer.Ordinal))
            || users.GetUserById(userId) is not { } user
            || !devices.CanAccessDevice(user, deviceId)
            || !user.HasPermission(PermissionKind.EnableVideoPlaybackTranscoding)
            || (Argument<bool?>(context, "enableTranscoding") ?? dto?.EnableTranscoding) == false
            || itemId == Guid.Empty
            || !IsPlayableItem(itemId, user, out var item))
        {
            return;
        }

        var profile = dto?.DeviceProfile ?? devices.GetCapabilities(deviceId)?.DeviceProfile;
        if (profile is null)
        {
            return;
        }

        var request = http.Request;
        var sourceId = Argument<string>(context, "mediaSourceId") ?? dto?.MediaSourceId ?? request.Query["MediaSourceId"].FirstOrDefault();
        var source = string.IsNullOrWhiteSpace(sourceId)
            ? playback.MediaSources.FirstOrDefault()
            : playback.MediaSources.FirstOrDefault(candidate => string.Equals(candidate.Id, sourceId, StringComparison.OrdinalIgnoreCase));
        if (source is null
            || !Guid.TryParse(source.Id, out var sourceItemId)
            || sourceItemId == Guid.Empty
            || source.Protocol != MediaProtocol.File
            || source.IsRemote
            || source.RequiresOpening
            || source.RequiresClosing
            || source.RunTimeTicks is not > 0
            || source.Path is not { Length: > 0 } path
            || !Path.IsPathFullyQualified(path)
            || string.Equals(Path.GetExtension(path), ".strm", StringComparison.OrdinalIgnoreCase)
            || !IsSourcePathAccessible(sourceItemId, item, user, path)
            || !File.Exists(path))
        {
            return;
        }

        var subtitleIndex = Argument<int?>(context, "subtitleStreamIndex") ?? dto?.SubtitleStreamIndex
            ?? QueryInteger(request, "SubtitleStreamIndex") ?? source.DefaultSubtitleStreamIndex;
        if (subtitleIndex is >= 0
            || (subtitleIndex is null && source.MediaStreams.Any(stream => stream.Type == MediaStreamType.Subtitle)))
        {
            // The enhanced transport carries only audio and video.
            return;
        }

        var selectedAudio = Argument<int?>(context, "audioStreamIndex") ?? dto?.AudioStreamIndex
            ?? QueryInteger(request, "AudioStreamIndex") ?? source.DefaultAudioStreamIndex;
        var audio = selectedAudio.HasValue
            ? source.MediaStreams.FirstOrDefault(stream => stream.Type == MediaStreamType.Audio && stream.Index == selectedAudio.Value)
            : source.MediaStreams.FirstOrDefault(stream => stream.Type == MediaStreamType.Audio);
        if (selectedAudio is < -1
            || (selectedAudio is >= 0 && audio is null)
            || (audio is not null && (audio.IsExternal
                || !user.HasPermission(PermissionKind.EnableAudioPlaybackTranscoding)
                || (Argument<int?>(context, "maxAudioChannels") ?? dto?.MaxAudioChannels ?? QueryInteger(request, "MaxAudioChannels")) is < 2)))
        {
            return;
        }

        var video = source.MediaStreams.FirstOrDefault(stream => stream.Type == MediaStreamType.Video && !stream.IsExternal);
        if (video is null
            || GetDimensions(video) is not { } dimensions
            || video.Rotation is not (null or 0)
            || GetVideoMode(video) is not { } sourceMode
            || FindInputRate(video) is not { } rate)
        {
            return;
        }

        var (inputWidth, inputHeight, outputWidth, outputHeight) = dimensions;
        var outputNumerator = rate.Denominator == 1001 ? 60000 : 60;
        var outputDenominator = rate.Denominator;
        var videoBitrate = outputHeight == 720 ? configuration.VideoBitrate480To720 : configuration.VideoBitrate720To1080;
        var requiredBandwidth = EnhancementRequest.BandwidthFor(videoBitrate, audio is not null);
        var limit = GetBitrateLimit(http, user, profile, Argument<int?>(context, "maxStreamingBitrate")
            ?? dto?.MaxStreamingBitrate ?? QueryInteger(request, "MaxStreamingBitrate"), requiredBandwidth);

        if (outputWidth <= 0 || videoBitrate <= 0 || requiredBandwidth > int.MaxValue || limit < requiredBandwidth)
            return;

        var client = principal.GetClient();
        var version = principal.GetVersion();
        var userAgent = request.Headers.UserAgent.ToString();
        string? ticket = null;
        string? offerId = null;
        foreach (var rendition in Rendition.Candidates(video, sourceMode, configuration,
            string.Equals(client, "Hills", StringComparison.OrdinalIgnoreCase)))
        {
            if (rendition.OutputMode != "sdr8" && videoBitrate > 20_000_000) continue;
            // An advertised ability to keep a video's native range does not establish
            // HDR10 output capability for an SDR title on the connected display.
            var preservesRange = rendition.OutputRange == video.VideoRangeType;
            var confirmedMain10 = (preservesRange && HillsAndroidProfile.SupportsMain10(
                client, version, userAgent, profile, source.SupportsDirectPlay, rendition.OutputMode))
                || configuration.VerifiedMain10Devices?.Any(entry => entry?.Supports(deviceId, version, rendition.OutputMode) == true) == true;
            if (!SupportsOutput(profile, outputWidth, outputHeight, (float)outputNumerator / outputDenominator,
                videoBitrate, audio is not null, rendition.OutputMode, rendition.OutputRange, confirmedMain10))
                continue;

            var enhancement = new EnhancementRequest(
                itemId, source.Id, userId, deviceId, playback.PlaySessionId, path, video.Index, audio?.Index ?? -1,
                inputWidth, inputHeight, outputWidth, outputHeight, rate.Numerator, rate.Denominator,
                source.RunTimeTicks.Value, videoBitrate, outputNumerator, outputDenominator,
                rendition.OutputMode == "sdr8" ? "h264" : "hevc", rendition.Mode)
            {
                EnableTrickplay = bool.TryParse(request.Query["EnableTrickplay"].FirstOrDefault(), out var enableTrickplay) && enableTrickplay
            };
            ticket = await sessions.OpenAsync(enhancement, http.RequestAborted).ConfigureAwait(false);
            if (ticket is not null)
            {
                offerId = offers.Create(enhancement, ticket, configuration);
                break;
            }
        }
        if (string.IsNullOrEmpty(ticket))
        {
            return;
        }

        source.Path = null;
        source.SupportsDirectPlay = false;
        source.SupportsDirectStream = false;
        source.SupportsTranscoding = true;
        source.TranscodingContainer = "ts";
        source.TranscodingSubProtocol = MediaStreamProtocol.hls;
        // Native TranscodingUrl values are relative to the client's Jellyfin server address.
        source.TranscodingUrl = offerId is not null
            ? "/MetalFin/start/" + offerId + "/master.m3u8"
            : "/MetalFin/hls/" + ticket + "/master.m3u8";
        source.DefaultAudioStreamIndex = audio?.Index;
        source.DefaultSubtitleStreamIndex = -1;
    }

    private long GetBitrateLimit(HttpContext context, User user, DeviceProfile profile, int? requested, long nominalBandwidth)
    {
        var limit = requested is > 0 ? requested.Value : nominalBandwidth;
        if (profile.MaxStreamingBitrate is { } profileLimit && profileLimit > 0)
        {
            limit = Math.Min(limit, profileLimit);
        }
        var remoteLimit = user.RemoteClientBitrateLimit.GetValueOrDefault();
        if (remoteLimit <= 0)
        {
            remoteLimit = server.Configuration.RemoteClientBitrateLimit;
        }

        return remoteLimit > 0 && !network.IsInLocalNetwork(context.GetNormalizedRemoteIP())
            ? Math.Min(limit, remoteLimit)
            : limit;
    }

    private bool IsPlayableItem(Guid itemId, User user, out Video? item)
    {
        item = library.GetItemById<Video>(itemId, user);
        return item is not null && item.GetPlayAccess(user) == PlayAccess.Full && item.IsVisible(user, false);
    }

    private bool IsSourcePathAccessible(Guid sourceItemId, Video? item, User user, string path)
    {
        if (item?.Id != sourceItemId && !IsPlayableItem(sourceItemId, user, out item))
        {
            return false;
        }

        return string.Equals(item?.Path, path, StringComparison.Ordinal);
    }

    internal static bool SupportsOutput(DeviceProfile profile, int width, int height, float fps, int bitrate, bool audio,
        string mode, VideoRangeType range, bool confirmedMain10)
    {
        var main10 = mode != "sdr8";
        var codec = main10 ? "hevc" : "h264";
        try
        {
            var videoConditions = new List<ProfileCondition>();
            foreach (var container in profile.ContainerProfiles ?? [])
            {
                if (container.Type == DlnaProfileType.Video && container.ContainsContainer("ts", true))
                    videoConditions.AddRange(container.Conditions ?? []);
            }

            foreach (var candidate in profile.CodecProfiles ?? [])
            {
                if (candidate.Type == CodecType.Video && candidate.ContainsAnyCodec(codec, "ts", true)
                    && candidate.ApplyConditions?.All(VideoCondition) != false)
                {
                    videoConditions.AddRange(candidate.Conditions ?? []);
                }
                else if (candidate.Type == CodecType.VideoAudio && audio
                    && candidate.ContainsAnyCodec("aac", "ts", true)
                    && candidate.ApplyConditions?.All(AudioCondition) != false
                    && candidate.Conditions?.All(AudioCondition) == false)
                {
                    return false;
                }
            }

            if (!videoConditions.All(OutputCondition)) return false;
            foreach (var candidate in profile.TranscodingProfiles ?? [])
            {
                if (candidate.Type != DlnaProfileType.Video || candidate.Context != EncodingContext.Streaming
                    || candidate.Protocol != MediaStreamProtocol.hls || candidate.EnableMpegtsM2TsMode
                    || !Contains(candidate.Container, "ts") || !Contains(candidate.VideoCodec, codec)
                    || (audio && (!Contains(candidate.AudioCodec, "aac") ||
                        (int.TryParse(candidate.MaxAudioChannels, NumberStyles.None, CultureInfo.InvariantCulture, out var channels) && channels < 2)))
                    || candidate.Conditions?.All(OutputCondition) == false)
                {
                    continue;
                }

                if (!main10 || confirmedMain10) return true;
                // No profile/range restriction can mean "unknown". Require affirmative support for both
                // from constraints applicable to this transport and this specific HLS alternative.
                var conditions = videoConditions.Concat(candidate.Conditions ?? []);
                if (Affirms(ProfileConditionValue.VideoProfile) && Affirms(ProfileConditionValue.VideoRangeType))
                    return true;

                bool Affirms(ProfileConditionValue property) => conditions.Any(condition => condition.Property == property
                    && condition.Condition is ProfileConditionType.Equals or ProfileConditionType.EqualsAny);
            }
        }
        catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or FormatException)
        {
            // Unknown condition or an operator Jellyfin cannot apply to this property.
        }
        return false;

        bool OutputCondition(ProfileCondition condition) => condition.Property switch
        {
            ProfileConditionValue.AudioChannels or ProfileConditionValue.AudioBitrate or ProfileConditionValue.AudioProfile
                or ProfileConditionValue.AudioSampleRate or ProfileConditionValue.AudioBitDepth or ProfileConditionValue.IsSecondaryAudio
                => !audio || AudioCondition(condition),
            _ => VideoCondition(condition)
        };
        bool VideoCondition(ProfileCondition condition) => ConditionProcessor.IsVideoConditionSatisfied(
            condition, width, height, main10 ? 10 : 8, bitrate, main10 ? "Main 10" : "high", range,
            main10 ? 123 : 42, fps, 188, null, false, false, null, audio ? 2 : 1, 1, audio ? 1 : 0, null, !main10, 0);
        bool AudioCondition(ProfileCondition condition) => ConditionProcessor.IsVideoAudioConditionSatisfied(
            condition, 2, EnhancementRequest.AudioBitrate, AudioSampleRate, null, "LC", false);
    }

    internal static string? GetVideoMode(MediaStream video)
    {
        if (video.DvProfile.HasValue || video.DvVersionMajor.HasValue || video.RpuPresentFlag == 1
            || video.ElPresentFlag == 1 || video.Hdr10PlusPresentFlag == true)
            return null;

        if (video.VideoRangeType == VideoRangeType.SDR && video.BitDepth is null or 8
            && video.PixelFormat is "yuv420p" or "yuvj420p"
            && video.ColorTransfer is not ("smpte2084" or "arib-std-b67"))
            return "sdr8";

        if (video.BitDepth != 10 || video.PixelFormat is not ("yuv420p10le" or "p010le")
            || video.ColorRange is not (null or "" or "tv"))
            return null;

        return (video.VideoRangeType, video.ColorPrimaries, video.ColorSpace, video.ColorTransfer) switch
        {
            (VideoRangeType.SDR, "bt709", "bt709", "bt709") => "sdr10",
            (VideoRangeType.HDR10, "bt2020", "bt2020nc", "smpte2084") => "pq10",
            (VideoRangeType.HLG, "bt2020", "bt2020nc", "arib-std-b67") => "hlg10",
            _ => null
        };
    }

    internal static (int InputWidth, int InputHeight, int OutputWidth, int OutputHeight)? GetDimensions(MediaStream video)
    {
        if (video.IsInterlaced || video.Width is not { } width || width <= 0 || width % 2 != 0)
        {
            return null;
        }

        if (video.IsAnamorphic == true)
        {
            // Jellyfin normalizes the probed display aspect ratio to these two labels.
            if (video.Height != 480 || width is not (704 or 720))
            {
                return null;
            }

            return video.AspectRatio switch
            {
                "4:3" => (640, 480, 960, 720),
                "16:9" => (854, 480, 1280, 720),
                _ => null
            };
        }

        if (video.IsAnamorphic != false || video.Height is not (480 or 720 or 1080)
            || width > (video.Height switch { 480 => 854, 720 => 1280, _ => 1920 }))
        {
            return null;
        }

        var height = video.Height.Value;
        if (height == 1080)
        {
            return (width, 1080, width, 1080);
        }

        var outputWidth = width == 854 && height == 480 ? 1280 : (int)(2 * Math.Round(width * 0.75));
        return (width, height, outputWidth, height * 3 / 2);
    }

    internal static (int Numerator, int Denominator)? FindInputRate(MediaStream video)
    {
        if (video.AverageFrameRate is not { } average || video.RealFrameRate is not { } real)
        {
            return null;
        }

        foreach (var rate in InputRates)
        {
            var expected = (double)rate.Numerator / rate.Denominator;
            if (Math.Abs(average - expected) < 0.011 && Math.Abs(real - expected) <= 0.04)
            {
                return rate;
            }
        }

        return null;
    }

    private static bool Contains(string? values, string value)
        => values?.Split(',', StringSplitOptions.TrimEntries | StringSplitOptions.RemoveEmptyEntries)
            .Contains(value, StringComparer.OrdinalIgnoreCase) == true;

    private static T? Argument<T>(ActionExecutingContext context, string key)
        => context.ActionArguments.TryGetValue(key, out var value) && value is T typed ? typed : default;

    private static int? QueryInteger(HttpRequest request, string key)
        => int.TryParse(request.Query[key].FirstOrDefault(), NumberStyles.Integer, CultureInfo.InvariantCulture, out var value)
            ? value
            : null;
}
