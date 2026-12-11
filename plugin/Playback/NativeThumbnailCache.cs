using MediaBrowser.Model.Dto;

namespace Jellyfin.Plugin.MetalFin.Playback;

internal sealed class NativeThumbnailCache
{
    internal sealed record Playback(string SessionId, Guid UserId, string DeviceId, Guid ItemId, Guid SourceId, BaseItemDto NowPlaying);

    private sealed record Key(Playback Playback, string Path, long Length, DateTime Modified, DateTime Created,
        int Stream, string Mode, int Height, long Position);

    private sealed class Job
    {
        public CancellationTokenSource Stop { get; } = new();
        public Task<byte[]?> Work { get; set; } = Task.FromResult<byte[]?>(null);
        public int Waiters { get; set; }
    }

    private const int MaxEntries = 128;
    private const int MaxBytes = 4 * 1024 * 1024;
    private const int MaxJobs = 6;
    private const int IdleMilliseconds = 60_000;
    private readonly object _sync = new();
    private readonly Dictionary<Key, (byte[] Jpeg, long Used)> _images = new();
    private readonly Dictionary<Key, Job> _jobs = new();
    private int _imageBytes;

    public async Task<byte[]?> GetAsync(Playback playback, string path, int stream, string mode, int height,
        long position, Func<CancellationToken, Task<byte[]?>> render, CancellationToken ct)
    {
        var source = new FileInfo(path);
        if (!source.Exists) return null;
        var key = new Key(playback, path, source.Length, source.LastWriteTimeUtc, source.CreationTimeUtc, stream, mode, height, position);
        Job job;
        lock (_sync)
        {
            ct.ThrowIfCancellationRequested();
            var now = Environment.TickCount64;
            if (_images.TryGetValue(key, out var cached) && now - cached.Used < IdleMilliseconds)
            {
                _images[key] = (cached.Jpeg, now);
                return cached.Jpeg;
            }

            RemoveImage(key);
            if (_jobs.TryGetValue(key, out var existing))
            {
                if (existing.Stop.IsCancellationRequested) return null;
                job = existing;
            }
            else
            {
                if (_jobs.Count >= MaxJobs) return null;
                job = new Job();
                _jobs.Add(key, job);
                job.Work = Task.Run(() => RenderAsync(key, job, render));
            }

            job.Waiters++;
        }

        try { return await job.Work.WaitAsync(ct).ConfigureAwait(false); }
        finally
        {
            lock (_sync)
            {
                if (--job.Waiters == 0 && _jobs.TryGetValue(key, out var current) && ReferenceEquals(job, current))
                    job.Stop.Cancel();
            }
        }
    }

    private async Task<byte[]?> RenderAsync(Key key, Job job, Func<CancellationToken, Task<byte[]?>> render)
    {
        try
        {
            var jpeg = await render(job.Stop.Token).ConfigureAwait(false);
            if (jpeg is null || jpeg.Length > MaxBytes) return null;
            var source = new FileInfo(key.Path);
            if (!source.Exists || source.Length != key.Length || source.LastWriteTimeUtc != key.Modified || source.CreationTimeUtc != key.Created)
                return null;

            lock (_sync)
            {
                if (job.Stop.IsCancellationRequested) return null;
                while (_images.Count >= MaxEntries || _imageBytes + jpeg.Length > MaxBytes)
                    RemoveImage(_images.MinBy(entry => entry.Value.Used).Key);

                _images.Add(key, (jpeg, Environment.TickCount64));
                _imageBytes += jpeg.Length;
                return jpeg;
            }
        }
        catch (OperationCanceledException) when (job.Stop.IsCancellationRequested) { return null; }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException) { return null; }
        finally
        {
            lock (_sync)
            {
                _jobs.Remove(key);
                job.Stop.Dispose();
            }
        }
    }

    public Task RemoveAsync(Func<Playback, bool> matches)
    {
        lock (_sync)
        {
            var now = Environment.TickCount64;
            foreach (var image in _images.Where(entry => matches(entry.Key.Playback) || now - entry.Value.Used >= IdleMilliseconds).ToArray())
                RemoveImage(image.Key);

            var retired = _jobs.Where(entry => matches(entry.Key.Playback)).Select(entry => entry.Value).ToArray();
            foreach (var job in retired) job.Stop.Cancel();
            return Task.WhenAll(retired.Select(job => job.Work));
        }
    }

    private void RemoveImage(Key key)
    {
        if (_images.Remove(key, out var old)) _imageBytes -= old.Jpeg.Length;
    }
}
