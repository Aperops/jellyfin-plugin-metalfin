using System.Security.Cryptography;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Controller.MediaEncoding;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed class SessionStore
{
    private readonly object _sync = new();
    private readonly Dictionary<string, PlaybackSession> _sessions = new(StringComparer.Ordinal);
    private readonly Dictionary<(Guid UserId, string DeviceId, string OriginalPlaySessionId), string> _stopAliases = new();
    private readonly SemaphoreSlim _encoder = new(1);
    private readonly ThumbnailRenderer _thumbnails;
    private readonly NativeThumbnailCache _nativeThumbnails = new();
    private readonly string _root;
    private readonly string _worker;
    private readonly ILogger<SessionStore> _log;
    private readonly Main10Preflight _preflight;
    private volatile bool _ready;

    public SessionStore(IApplicationPaths paths, IMediaEncoder mediaEncoder, ILogger<SessionStore> log)
    {
        _log = log;
        _root = Path.Combine(paths.CachePath, "metalfin-v1");
        _worker = Path.Combine(Path.GetDirectoryName(typeof(SessionStore).Assembly.Location)!, "worker", "segment.py");
        _thumbnails = new ThumbnailRenderer(() => mediaEncoder.EncoderPath);
        _preflight = new Main10Preflight(_worker, _encoder, log);
    }

    internal void Initialize()
    {
        if (!OperatingSystem.IsMacOS()) return;
        try
        {
            Directory.CreateDirectory(_root, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            // Session directories are private to this plugin. Clean abandoned jobs after an unclean server exit.
            foreach (var dir in new DirectoryInfo(_root).EnumerateDirectories())
                if (Guid.TryParseExact(dir.Name, "N", out _) && dir.LinkTarget is null)
                    dir.Delete(true);
            _ready = true;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            _log.LogError("Cannot initialize the MetalFin transcode cache ({Type}); using Jellyfin playback.", ex.GetType().Name);
        }
    }

    internal async Task<string?> OpenAsync(EnhancementRequest request, CancellationToken ct)
    {
        if (!_ready || request.RuntimeTicks <= 0 || request.RuntimeTicks > TimeSpan.FromDays(2).Ticks ||
            !OperatingSystem.IsMacOS() || !File.Exists(_worker) ||
            !File.Exists(Path.Combine(Path.GetDirectoryName(_worker)!, "..", "native", "jellyfin-metalfin-vt")))
            return null;
        if (request.VideoMode != "sdr8" && !await _preflight.CheckAsync(request, ct).ConfigureAwait(false))
            return null;
        lock (_sync)
        {
            foreach (var (key, session) in _sessions)
            {
                if (session.Request != request) continue;
                session.Touch();
                return key;
            }

            if (_sessions.Count >= 24) return null;
            var ticket = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(24));
            var sessionPath = Path.Combine(_root, Guid.NewGuid().ToString("N"));
            _sessions.Add(ticket, new PlaybackSession(request, sessionPath, _worker, _encoder, _thumbnails, _log));
            _log.LogInformation("Prepared MetalFin enhancement {InHeight}p to {OutHeight}p, {Num}/{Den} fps", request.InputHeight, request.OutputHeight, request.OutputFrameRateNumerator, request.OutputFrameRateDenominator);
            return ticket;
        }
    }

    internal PlaybackSession? Find(string ticket)
    {
        if (ticket.Length != 48) return null;
        lock (_sync)
        {
            if (!_sessions.TryGetValue(ticket, out var s)) return null;
            s.Touch();
            return s;
        }
    }

    internal PlaybackSession? FindForThumbnails(Guid userId, string deviceId, Guid itemId, Guid sourceId)
    {
        lock (_sync)
        {
            var session = _sessions.Values
                .Where(s => s.Request.UserId == userId && s.Request.DeviceId == deviceId && s.Request.ItemId == itemId
                    && Guid.TryParse(s.Request.MediaSourceId, out var id) && id == sourceId)
                .MaxBy(s => s.LastUsed);
            session?.Touch();
            return session;
        }
    }

    internal bool ThumbnailColorWasRejected(string path, DateTime modified, int stream, string mode)
        => _preflight.ThumbnailColorWasRejected(path, modified, stream, mode);

    internal async Task<byte[]?> RenderNativeThumbnailAsync(NativeThumbnailCache.Playback playback, string path, int stream, string mode, int height,
        long runtimeTicks, int index, CancellationToken ct)
    {
        var position = (long)index * PlaybackSession.ThumbnailIntervalMilliseconds;
        if (position < 0 || position * TimeSpan.TicksPerMillisecond >= runtimeTicks) return null;

        try
        {
            return await _nativeThumbnails.GetAsync(playback, path, stream, mode, height, position, RenderAsync, ct)
                .ConfigureAwait(false);
        }
        catch (Exception ex) when (ex is IOException or TimeoutException or UnauthorizedAccessException or System.ComponentModel.Win32Exception)
        {
            _log.LogDebug("MetalFin native thumbnail failed ({Type})", ex.GetType().Name);
            return null;
        }

        async Task<byte[]?> RenderAsync(CancellationToken stopped)
        {
            try
            {
                if (mode != "sdr8" && !await _preflight.CheckThumbnailColorAsync(path, stream, mode, position, stopped).ConfigureAwait(false))
                    return null;
                return await _thumbnails.RenderAsync(path, stream, mode, PlaybackSession.PreviewWidth, height, position, stopped)
                    .ConfigureAwait(false);
            }
            catch (Exception ex) when (ex is IOException or TimeoutException or UnauthorizedAccessException or System.ComponentModel.Win32Exception)
            {
                _log.LogDebug("MetalFin native thumbnail failed ({Type})", ex.GetType().Name);
                return null;
            }
        }
    }

    internal void KeepAlive(string device, string playSession)
    {
        if (string.IsNullOrEmpty(playSession)) return;
        lock (_sync)
        {
            foreach (var s in _sessions.Values)
            {
                if (s.Request.DeviceId == device &&
                    (s.Request.PlaySessionId == playSession
                     || (_stopAliases.TryGetValue((s.Request.UserId, device, playSession), out var aliased)
                         && s.Request.PlaySessionId == aliased)))
                {
                    s.Touch();
                }
            }
        }
    }

    internal void SetStopAlias(EnhancementRequest original, string activePlaySession)
    {
        lock (_sync)
            _stopAliases[(original.UserId, original.DeviceId, original.PlaySessionId)] = activePlaySession;
    }

    internal Task StopPlaybackAsync(string device, string? playSession, Guid? item, Guid? user)
    {
        List<string>? aliases = null;
        lock (_sync)
        {
            if (!string.IsNullOrEmpty(playSession))
            {
                foreach (var key in _stopAliases.Keys.Where(k =>
                    k.DeviceId == device && k.OriginalPlaySessionId == playSession && (!user.HasValue || k.UserId == user.Value)).ToArray())
                {
                    if (_stopAliases.Remove(key, out var target))
                    {
                        aliases ??= [];
                        aliases.Add(target);
                    }
                }
            }
        }

        return Task.WhenAll(
            _nativeThumbnails.RemoveAsync(s => s.DeviceId == device && (!user.HasValue || s.UserId == user)
                && (!item.HasValue || s.ItemId == item || s.SourceId == item)),
            RemoveAsync(s => s.Request.DeviceId == device && (!user.HasValue || s.Request.UserId == user) &&
                (!string.IsNullOrEmpty(playSession)
                    ? (s.Request.PlaySessionId == playSession || (aliases is not null && aliases.Contains(s.Request.PlaySessionId)))
                    : item.HasValue && s.Request.ItemId == item)));
    }

    internal Task SweepAsync()
    {
        var config = Plugin.Instance?.Configuration;
        return Task.WhenAll(_nativeThumbnails.RemoveAsync(s => config?.Enabled != true || config.AllowedUserIds?.Contains(s.UserId) != true
                || (config.AllowedDeviceIds is { Length: > 0 } allowed && !allowed.Contains(s.DeviceId, StringComparer.Ordinal))),
            RemoveAsync(s => Environment.TickCount64 - s.LastUsed > 180_000));
    }

    internal Task StopAllAsync() => Task.WhenAll(_nativeThumbnails.RemoveAsync(_ => true), RemoveAsync(_ => true));

    private Task RemoveAsync(Func<PlaybackSession, bool> matches)
    {
        PlaybackSession[] retiring;
        lock (_sync)
        {
            var keys = _sessions.Where(p => matches(p.Value)).Select(p => p.Key).ToArray();
            retiring = new PlaybackSession[keys.Length];
            for (int i = 0; i < keys.Length; i++)
            {
                retiring[i] = _sessions[keys[i]];
                _sessions.Remove(keys[i]);
            }
            if (keys.Length > 0 && _stopAliases.Count > 0)
            {
                var retiredSessions = retiring.Select(s => s.Request.PlaySessionId).ToHashSet(StringComparer.Ordinal);
                foreach (var aliasKey in _stopAliases.Where(p => retiredSessions.Contains(p.Value)).Select(p => p.Key).ToArray())
                    _stopAliases.Remove(aliasKey);
            }
        }

        return Task.WhenAll(retiring.Select(s => s.RetireAsync()));
    }
}
