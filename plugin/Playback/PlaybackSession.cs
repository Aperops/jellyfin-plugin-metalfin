using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

internal sealed partial class PlaybackSession
{
    private readonly string _directory;
    private readonly string _worker;
    private const int CacheLimit = 3;
    private readonly object _sync = new();
    private readonly CancellationTokenSource _closed = new();
    private Batch? _active;
    private readonly SemaphoreSlim _encoder;
    private readonly ILogger _log;
    private long _lastUsed = Environment.TickCount64;
    private int _reportedFirstSegment;
    private bool _retired;
    public EnhancementRequest Request { get; }
    public long LastUsed => Interlocked.Read(ref _lastUsed);
    public int SegmentFrames { get; }
    public long TotalFrames { get; }
    public int Count { get; }

    private sealed class Batch(int first, int count)
    {
        public int First { get; } = first;
        public int End => First + count;
        public bool Contains(int index) => index >= First && index < End;
        public TaskCompletionSource[] Published { get; } = Enumerable.Range(0, count)
            .Select(_ => new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously)).ToArray();
        public CancellationTokenSource Stop { get; } = new();
        public Task Work { get; set; } = Task.CompletedTask;
        public int Waiters { get; set; }
        public TaskCompletionSource Idle { get; set; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
    }

    public PlaybackSession(
        EnhancementRequest request, string directory, string worker, SemaphoreSlim encoder, ThumbnailRenderer thumbnails, ILogger log)
    {
        Request = request;
        _directory = directory;
        _worker = worker;
        _encoder = encoder;
        _thumbnails = thumbnails;
        _log = log;
        // One second (1.001 s for NTSC) lands on an input frame at all supported cadences.
        SegmentFrames = 60;
        TotalFrames = (long)decimal.Ceiling((decimal)request.RuntimeTicks * request.OutputFrameRateNumerator /
            (TimeSpan.TicksPerSecond * (decimal)request.OutputFrameRateDenominator));
        Count = checked((int)((TotalFrames + SegmentFrames - 1) / SegmentFrames));
    }

    public void Touch() => Interlocked.Exchange(ref _lastUsed, Environment.TickCount64);

    private double Seconds(long frames) =>
        (double)frames * Request.OutputFrameRateDenominator / Request.OutputFrameRateNumerator;

    public string MasterPlaylist(string pathPrefix = "")
    {
        var r = Request;
        // Leave headroom for MPEG-TS overhead and per-segment peak bitrate.
        var bandwidth = r.RequiredBandwidth;
        var outputMode = r.Rendition.OutputMode;
        var videoRange = outputMode switch { "pq10" => "PQ", "hlg10" => "HLG", _ => "SDR" };
        var version = outputMode == "sdr8" ? 3 : 8;
        var codecs = r.AudioStreamIndex >= 0 ? "hev1.2.4.L123.B0,mp4a.40.2" : "hev1.2.4.L123.B0";
        var variant = outputMode == "sdr8" ? "" : $",VIDEO-RANGE={videoRange},CODECS=\"{codecs}\"";
        return FormattableString.Invariant($"#EXTM3U\n#EXT-X-VERSION:{version}\n#EXT-X-INDEPENDENT-SEGMENTS\n#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},RESOLUTION={r.OutputWidth}x{r.OutputHeight},FRAME-RATE={(double)r.OutputFrameRateNumerator / r.OutputFrameRateDenominator:0.000}{variant}\n{pathPrefix}video.m3u8\n");
    }

    public string MediaPlaylist()
    {
        var s = new StringBuilder("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-INDEPENDENT-SEGMENTS\n");
        s.Append(CultureInfo.InvariantCulture, $"#EXT-X-TARGETDURATION:{Math.Max(1, (int)Math.Round(Seconds(SegmentFrames), MidpointRounding.AwayFromZero))}\n#EXT-X-MEDIA-SEQUENCE:0\n");
        for (int i = 0; i < Count; i++)
        {
            var frames = Math.Min(SegmentFrames, TotalFrames - (long)i * SegmentFrames);
            s.Append(CultureInfo.InvariantCulture, $"#EXTINF:{Seconds(frames):0.000000},\n{i}.ts\n");
        }

        return s.Append("#EXT-X-ENDLIST\n").ToString();
    }

    public async Task<byte[]> SegmentAsync(int index, CancellationToken aborted, Func<Task>? onOpeningSuccessor = null)
    {
        if (!OperatingSystem.IsMacOS()) throw new PlatformNotSupportedException();
        using var cancel = CancellationTokenSource.CreateLinkedTokenSource(aborted, _closed.Token);
        var ct = cancel.Token;
        Touch();
        try
        {
            while (true)
            {
                FileStream? cached;
                Batch? batch = null;
                Task? busy = null;
                bool openingSuccessor = false;
                lock (_sync)
                {
                    ct.ThrowIfCancellationRequested();
                    if (_retired) throw new OperationCanceledException();
                    cached = OpenCached(index);
                    if (cached is null)
                    {
                        var current = _active;
                        if (current is not null && !current.Work.IsCompleted && !current.Stop.IsCancellationRequested && current.Contains(index))
                        {
                            batch = current;
                            // The first segment has finished, this successor is still being verified,
                            // and this request holds its place in the active opening batch.
                            openingSuccessor = onOpeningSuccessor is not null && index is 1 or 2
                                && current.First == 0 && current.Published[0].Task.IsCompletedSuccessfully;
                        }
                        else if (current is { Waiters: > 0 })
                            busy = current.Idle.Task;
                        else
                            batch = StartBatch(index, current);

                        if (batch is not null && batch.Waiters++ == 0)
                            batch.Idle = new(TaskCreationOptions.RunContinuationsAsynchronously);
                    }
                    else if (_active is { Waiters: 0 } speculative && !speculative.Contains(index) && !speculative.Work.IsCompleted)
                        speculative.Stop.Cancel();
                }

                if (cached is not null)
                    return await ReadAsync(cached, ct).ConfigureAwait(false);
                if (busy is not null)
                {
                    await busy.WaitAsync(ct).ConfigureAwait(false);
                    continue;
                }

                try
                {
                    if (openingSuccessor)
                        await onOpeningSuccessor!().ConfigureAwait(false);
                    return await ReadPublishedAsync(index, batch!, ct).ConfigureAwait(false);
                }
                finally
                {
                    lock (_sync)
                    {
                        if (--batch!.Waiters == 0)
                        {
                            if (ct.IsCancellationRequested && !batch.Work.IsCompleted)
                                batch.Stop.Cancel();
                            batch.Idle.TrySetResult();
                        }
                    }
                }
            }
        }
        finally { Touch(); }
    }

    private async Task<byte[]> ReadPublishedAsync(int index, Batch batch, CancellationToken ct)
    {
        // Each notification follows an atomic rename. Also wake readers on worker failure
        // or exit so cancellation and unsupported input cannot strand an HTTP request.
        var published = batch.Published[index - batch.First].Task;
        await Task.WhenAny(published, batch.Work).WaitAsync(ct).ConfigureAwait(false);
        ct.ThrowIfCancellationRequested();
        FileStream? stream;
        lock (_sync) stream = OpenCached(index);
        if (stream is not null)
            return await ReadAsync(stream, ct).ConfigureAwait(false);
        await batch.Work.WaitAsync(ct).ConfigureAwait(false);
        throw new IOException($"Segment encoder did not publish segment {index}.");
    }

    private string SegmentPath(int index) => Path.Combine(_directory, $"{index}.ts");

    // Open under _sync so a concurrent eviction cannot unlink the file between lookup and open.
    private FileStream? OpenCached(int index)
    {
        var path = SegmentPath(index);
        return File.Exists(path) ? new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete,
            4096, FileOptions.Asynchronous | FileOptions.SequentialScan) : null;
    }

    private async Task<byte[]> ReadAsync(FileStream stream, CancellationToken ct)
    {
        using (stream)
        {
            var bytes = new byte[checked((int)stream.Length)];
            await stream.ReadExactlyAsync(bytes, ct).ConfigureAwait(false);
            if (Interlocked.Exchange(ref _reportedFirstSegment, 1) == 0)
                _log.LogInformation("Serving first verified MetalFin segment: {Codec} {Mode}, {Width}x{Height}, {Num}/{Den} fps",
                    Request.VideoCodec, Request.VideoMode, Request.OutputWidth, Request.OutputHeight,
                    Request.OutputFrameRateNumerator, Request.OutputFrameRateDenominator);
            return bytes;
        }
    }

    private Batch StartBatch(int index, Batch? previous)
    {
        // Hills buffers several segments at startup. A seek elsewhere prioritizes its first segment.
        var readAhead = previous is null ? index == 0 : index == previous.End && !previous.Stop.IsCancellationRequested;
        var count = readAhead ? Math.Min(CacheLimit, Count - index) : 1;
        if (previous is not null && !previous.Work.IsCompleted && !File.Exists(SegmentPath(previous.End - 1)))
            previous.Stop.Cancel();
        var batch = new Batch(index, count);
        _active = batch;
        batch.Work = Task.Run(() => RunBatchAsync(batch, previous));
        return batch;
    }

    private async Task RunBatchAsync(Batch batch, Batch? previous)
    {
        if (previous is not null)
        {
            await previous.Work.ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
            previous.Stop.Dispose();
        }

        var ct = batch.Stop.Token;
        await _encoder.WaitAsync(ct).ConfigureAwait(false);
        try
        {
            ct.ThrowIfCancellationRequested();
            if (!OperatingSystem.IsMacOS()) throw new PlatformNotSupportedException();
            Directory.CreateDirectory(_directory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            lock (_sync)
            {
                // Reserve space for the entire run before the worker starts publishing.
                var old = new DirectoryInfo(_directory).EnumerateFiles("*.ts")
                    .Where(f => !batch.Contains(int.Parse(Path.GetFileNameWithoutExtension(f.Name), CultureInfo.InvariantCulture)))
                    .OrderByDescending(f => f.LastWriteTimeUtc);
                foreach (var file in old.Skip(CacheLimit - (batch.End - batch.First)))
                    file.Delete();
            }
            await EncodeAsync(batch, ct).ConfigureAwait(false);
        }
        finally
        {
            try
            {
                // A killed worker cannot remove its temporary directory (older workers used a file).
                if (Directory.Exists(_directory))
                {
                    foreach (var part in new DirectoryInfo(_directory).EnumerateFileSystemInfos($".{batch.First}.ts-*.part"))
                    {
                        if (part is DirectoryInfo dir) dir.Delete(true);
                        else part.Delete();
                    }
                }
            }
            finally { _encoder.Release(); }
        }
    }

    private async Task EncodeAsync(Batch batch, CancellationToken ct)
    {
        string spec = Path.Combine(_directory, "spec.json");
        if (!File.Exists(spec))
        {
            var r = Request;
            var json = JsonSerializer.Serialize(new
            {
                SourcePath = r.Path,
                VideoIndex = r.VideoStreamIndex,
                AudioIndex = r.AudioStreamIndex < 0 ? (int?)null : r.AudioStreamIndex,
                Width = r.InputWidth, Height = r.InputHeight, r.OutputWidth, r.OutputHeight,
                InputFpsNum = r.FrameRateNumerator, InputFpsDen = r.FrameRateDenominator,
                OutputFpsNum = r.OutputFrameRateNumerator, OutputFpsDen = r.OutputFrameRateDenominator,
                DurationTicks = r.RuntimeTicks, r.VideoBitrate, r.VideoMode, SegmentFrames
            });
            // One serialized writer per session. Retrying after a cancellation must never see a partial spec.
            await File.WriteAllTextAsync(spec + ".part", json, ct).ConfigureAwait(false);
            File.Move(spec + ".part", spec, true);
        }

        var info = new ProcessStartInfo("/usr/bin/python3") { UseShellExecute = false, RedirectStandardOutput = true };
        foreach (var arg in new[] { "-I", _worker, "--spec", spec, "--index", batch.First.ToString(CultureInfo.InvariantCulture),
            "--count", (batch.End - batch.First).ToString(CultureInfo.InvariantCulture), "--output", SegmentPath(batch.First), "--notify-published" })
            info.ArgumentList.Add(arg);
        using var process = new Process { StartInfo = info };
        process.OutputDataReceived += (_, line) =>
        {
            if (int.TryParse(line.Data, NumberStyles.None, CultureInfo.InvariantCulture, out var index) && batch.Contains(index))
                batch.Published[index - batch.First].TrySetResult();
        };
        if (!process.Start()) throw new IOException("Could not start the segment encoder.");
        process.BeginOutputReadLine();
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(60));
        try
        {
            await process.WaitForExitAsync(timeout.Token).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            try { ProcessTermination.KillTree(process); }
            catch (InvalidOperationException) { }
            await process.WaitForExitAsync().ConfigureAwait(false);
            ct.ThrowIfCancellationRequested();
            throw new TimeoutException("Segment encoder timed out.");
        }

        if (process.ExitCode != 0)
            throw new IOException($"Segment encoder returned {process.ExitCode} for segment {batch.First}.");
    }

    public async Task RetireAsync()
    {
        Batch? batch;
        Task[] thumbnails;
        lock (_sync)
        {
            if (_retired) return;
            _retired = true;
            batch = _active;
            batch?.Stop.Cancel();
            thumbnails = RetireThumbnails();
        }
        await _closed.CancelAsync().ConfigureAwait(false);
        if (batch is not null)
            await batch.Work.ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
        await Task.WhenAll(thumbnails).ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
        try
        {
            lock (_sync)
                if (Directory.Exists(_directory)) Directory.Delete(_directory, true);
        }
        catch (IOException ex) { _log.LogWarning("MetalFin cache cleanup failed ({Type})", ex.GetType().Name); }
        catch (UnauthorizedAccessException ex) { _log.LogWarning("MetalFin cache cleanup failed ({Type})", ex.GetType().Name); }
    }
}
