using System.Collections.Concurrent;
using System.Security.Cryptography;
using System.Text.Json;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed class PlaybackOfferStore
{
    private const int MaxOffers = 64;
    private static readonly TimeSpan OfferLifetime = TimeSpan.FromMinutes(30);
    private readonly object _sync = new();
    private readonly Dictionary<string, PlaybackOffer> _offers = new(StringComparer.Ordinal);

    internal static string SerializeConfig(PluginConfiguration config) => JsonSerializer.Serialize(config);

    internal string? Create(EnhancementRequest request, string initialTicket, PluginConfiguration config)
    {
        try
        {
            var file = new FileInfo(request.Path);
            if (!file.Exists || file.Length <= 0) return null;

            var now = DateTimeOffset.UtcNow;
            var id = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(24));
            var offer = new PlaybackOffer(
                request, initialTicket, file.Length, file.LastWriteTimeUtc,
                SerializeConfig(config), now + OfferLifetime);
            lock (_sync)
            {
                PurgeExpiredLocked(now);
                while (_offers.Count >= MaxOffers)
                {
                    var oldest = _offers.MinBy(pair => pair.Value.LastUsed).Key;
                    _offers.Remove(oldest);
                }
                _offers.Add(id, offer);
            }
            return id;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            return null;
        }
    }

    internal PlaybackOffer? Find(string offerId)
    {
        if (offerId.Length != 48) return null;
        var now = DateTimeOffset.UtcNow;
        lock (_sync)
        {
            if (!_offers.TryGetValue(offerId, out var offer)) return null;
            if (offer.Expires <= now)
            {
                _offers.Remove(offerId);
                return null;
            }
            offer.Touch();
            return offer;
        }
    }

    internal void Sweep()
    {
        var now = DateTimeOffset.UtcNow;
        lock (_sync) PurgeExpiredLocked(now);
    }

    internal void RemoveAll()
    {
        lock (_sync) _offers.Clear();
    }

    private void PurgeExpiredLocked(DateTimeOffset now)
    {
        foreach (var id in _offers.Where(pair => pair.Value.Expires <= now).Select(pair => pair.Key).ToArray())
            _offers.Remove(id);
    }

    internal sealed class PlaybackOffer(
        EnhancementRequest request,
        string initialTicket,
        long length,
        DateTime modified,
        string configuration,
        DateTimeOffset expires)
    {
        private long _lastUsed = Environment.TickCount64;
        public EnhancementRequest Request { get; } = request;
        public string CurrentTicket { get; set; } = initialTicket;
        public long Length { get; } = length;
        public DateTime Modified { get; } = modified;
        public string Configuration { get; } = configuration;
        public DateTimeOffset Expires { get; } = expires;
        public SemaphoreSlim Gate { get; } = new(1, 1);
        public long LastUsed => Interlocked.Read(ref _lastUsed);
        public void Touch() => Interlocked.Exchange(ref _lastUsed, Environment.TickCount64);
    }
}
