using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

internal sealed partial class PlaybackSession
{
    internal const int ThumbnailIntervalMilliseconds = 10_000;
    internal const int PreviewWidth = 160;
    private const int ThumbnailCacheEntries = 48;
    private const int ThumbnailCacheBytes = 2 * 1024 * 1024;
    private const int MaxThumbnailJobs = 3;

    private readonly ThumbnailRenderer _thumbnails;
    private readonly Dictionary<int, (byte[] Bytes, long Used)> _thumbnailCache = new();
    private readonly Dictionary<int, ThumbnailJob> _thumbnailJobs = new();
    private int _thumbnailBytes;
    private long _thumbnailUse;

    public int PreviewHeight => GetPreviewHeight(Request.OutputWidth, Request.OutputHeight);

    internal static int GetPreviewHeight(int width, int height)
        => GetPreviewHeight((double)width, height);

    internal static int GetPreviewHeight(double width, double height)
        => Math.Clamp(2 * (int)Math.Round(PreviewWidth * height / (2 * width),
            MidpointRounding.AwayFromZero), 2, 320);

    private sealed class ThumbnailJob
    {
        public CancellationTokenSource Stop { get; } = new();
        public Task<byte[]?> Work { get; set; } = Task.FromResult<byte[]?>(null);
        public int Waiters { get; set; }
    }

    public async Task<byte[]?> ThumbnailAsync(int index, CancellationToken aborted)
    {
        var position = (long)index * ThumbnailIntervalMilliseconds;
        if (position < 0 || position * TimeSpan.TicksPerMillisecond >= Request.RuntimeTicks)
            return null;

        ThumbnailJob job;
        lock (_sync)
        {
            aborted.ThrowIfCancellationRequested();
            if (_retired) return null;
            if (_thumbnailCache.TryGetValue(index, out var cached))
            {
                _thumbnailCache[index] = (cached.Bytes, ++_thumbnailUse);
                return cached.Bytes;
            }

            if (_thumbnailJobs.TryGetValue(index, out var existing))
            {
                if (existing.Stop.IsCancellationRequested) return null;
                job = existing;
            }
            else
            {
                if (_thumbnailJobs.Count >= MaxThumbnailJobs) return null;
                job = new ThumbnailJob();
                _thumbnailJobs.Add(index, job);
                job.Work = Task.Run(() => RunThumbnailAsync(index, position, job));
            }

            job.Waiters++;
        }

        try { return await job.Work.WaitAsync(aborted).ConfigureAwait(false); }
        finally
        {
            lock (_sync)
            {
                if (--job.Waiters == 0 && _thumbnailJobs.TryGetValue(index, out var current) && ReferenceEquals(job, current))
                    job.Stop.Cancel();
            }
        }
    }

    private async Task<byte[]?> RunThumbnailAsync(int index, long position, ThumbnailJob job)
    {
        try
        {
            var bytes = await _thumbnails.RenderAsync(Request.Path, Request.VideoStreamIndex, Request.Rendition.SourceMode,
                PreviewWidth, PreviewHeight, position, job.Stop.Token)
                .ConfigureAwait(false);
            lock (_sync)
            {
                if (_retired || job.Stop.IsCancellationRequested || bytes is null) return null;
                while (_thumbnailCache.Count >= ThumbnailCacheEntries || _thumbnailBytes + bytes.Length > ThumbnailCacheBytes)
                {
                    var oldest = _thumbnailCache.MinBy(entry => entry.Value.Used);
                    _thumbnailCache.Remove(oldest.Key);
                    _thumbnailBytes -= oldest.Value.Bytes.Length;
                }
                _thumbnailCache.Add(index, (bytes, ++_thumbnailUse));
                _thumbnailBytes += bytes.Length;
                return bytes;
            }
        }
        catch (OperationCanceledException) when (job.Stop.IsCancellationRequested) { return null; }
        catch (Exception ex) when (ex is IOException or TimeoutException or System.ComponentModel.Win32Exception)
        {
            _log.LogDebug("MetalFin thumbnail failed ({Type})", ex.GetType().Name);
            return null;
        }
        finally
        {
            lock (_sync)
            {
                _thumbnailJobs.Remove(index);
                job.Stop.Dispose();
            }
        }
    }

    // Called under _sync. The worker observes cancellation and joins before the session retires.
    private Task[] RetireThumbnails()
    {
        _thumbnailCache.Clear();
        _thumbnailBytes = 0;
        var jobs = _thumbnailJobs.Values.ToArray();
        foreach (var job in jobs) job.Stop.Cancel();
        return jobs.Select(job => (Task)job.Work).ToArray();
    }
}
