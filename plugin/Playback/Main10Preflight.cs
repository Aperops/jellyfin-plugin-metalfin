using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using Microsoft.Extensions.Caching.Memory;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

// PlaybackInfo also runs on the item detail page. Probe media headers per revision and the
// processing/encoding pipeline per geometry, cadence and mode, without encoding the title.
internal sealed class Main10Preflight(string worker, SemaphoreSlim encoder, ILogger log)
{
    private readonly MemoryCache _cache = new(new MemoryCacheOptions { SizeLimit = 256 });
    private readonly SemaphoreSlim _sourceProbe = new(1);
    private readonly SemaphoreSlim _capabilityProbe = new(1);
    // A long-GOP preview seek must not queue a player's source check behind the JPEG request.
    private readonly SemaphoreSlim _thumbnailProbe = new(1);
    private sealed record Source(string Path, long Length, DateTime Modified, DateTime Created, int Stream, string Mode);
    private sealed record ThumbnailColor(string Path, DateTime Modified, int Stream, string Mode);
    private sealed record ThumbnailSample(ThumbnailColor File, long Length, DateTime Created, long Position);
    private sealed record Capability(string Mode, int Width, int Height, int OutWidth, int OutHeight, string InFps, string OutFps);

    public async Task<bool> CheckAsync(EnhancementRequest request, CancellationToken ct)
    {
        try
        {
            var file = new FileInfo(request.Path);
            var source = new Source(file.FullName, file.Length, file.LastWriteTimeUtc, file.CreationTimeUtc, request.VideoStreamIndex, request.VideoMode);
            var capability = new Capability(request.VideoMode, request.InputWidth, request.InputHeight, request.OutputWidth, request.OutputHeight,
                FormattableString.Invariant($"{request.FrameRateNumerator}/{request.FrameRateDenominator}"),
                FormattableString.Invariant($"{request.OutputFrameRateNumerator}/{request.OutputFrameRateDenominator}"));

            if (!await CheckCachedAsync(source, ["--check-source", source.Path, "--video-index", Number(source.Stream),
                    "--video-mode", source.Mode], _sourceProbe, ct).ConfigureAwait(false))
                return false;
            if (!await CheckCachedAsync(capability, ["--check-capability", "--video-mode", capability.Mode,
                    "--width", Number(capability.Width), "--height", Number(capability.Height),
                    "--output-width", Number(capability.OutWidth), "--output-height", Number(capability.OutHeight),
                    "--in-fps", capability.InFps, "--out-fps", capability.OutFps], _capabilityProbe, ct).ConfigureAwait(false))
                return false;
            file.Refresh();
            return file.Exists && file.Length == source.Length && file.LastWriteTimeUtc == source.Modified && file.CreationTimeUtc == source.Created;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or Win32Exception)
        {
            log.LogDebug("MetalFin Main10 probe unavailable ({Type})", ex.GetType().Name);
            return false;
        }
    }

    public bool ThumbnailColorWasRejected(string path, DateTime modified, int stream, string mode)
        => _cache.TryGetValue(new ThumbnailColor(path, modified, stream, mode), out bool supported) && !supported;

    public async Task<bool> CheckThumbnailColorAsync(string path, int stream, string mode, long position, CancellationToken ct)
    {
        var file = new FileInfo(path);
        if (!file.Exists) return false;
        var source = new ThumbnailColor(file.FullName, file.LastWriteTimeUtc, stream, mode);
        if (ThumbnailColorWasRejected(source.Path, source.Modified, stream, mode)) return false;
        var sample = new ThumbnailSample(source, file.Length, file.CreationTimeUtc, position);
        var timestamp = position.ToString(CultureInfo.InvariantCulture);
        if (!await CheckCachedAsync(sample, ["--check-source", source.Path, "--video-index", Number(stream),
                "--video-mode", mode, "--color-only", "--position-ms", timestamp], _thumbnailProbe, ct).ConfigureAwait(false))
        {
            if (_cache.TryGetValue(sample, out bool supported) && !supported)
                _cache.Set(source, false, new MemoryCacheEntryOptions().SetSize(1).SetAbsoluteExpiration(TimeSpan.FromMinutes(1)));
            return false;
        }

        file.Refresh();
        return file.Exists && file.LastWriteTimeUtc == source.Modified && file.Length == sample.Length && file.CreationTimeUtc == sample.Created;
    }

    private async Task<bool> CheckCachedAsync(object key, string[] args, SemaphoreSlim gate, CancellationToken ct)
    {
        if (_cache.TryGetValue(key, out bool supported)) return supported;
        if (!await gate.WaitAsync(TimeSpan.FromSeconds(8), ct).ConfigureAwait(false)) return false;
        try
        {
            if (_cache.TryGetValue(key, out supported)) return supported;
            var usesEncoder = key is Capability;
            if (usesEncoder && !await encoder.WaitAsync(TimeSpan.FromSeconds(2), ct).ConfigureAwait(false)) return false;
            try
            {
                supported = await RunAsync(args, ct).ConfigureAwait(false);
                _cache.Set(key, supported, new MemoryCacheEntryOptions()
                    .SetSize(1).SetAbsoluteExpiration(supported ? TimeSpan.FromHours(4) : TimeSpan.FromMinutes(1)));
                if (!supported)
                    log.LogDebug("MetalFin Main10 {Probe} did not pass. Skipping this rendition.", args[0]);
                return supported;
            }
            finally { if (usesEncoder) encoder.Release(); }
        }
        finally { gate.Release(); }
    }

    private async Task<bool> RunAsync(string[] args, CancellationToken ct)
    {
        var start = new ProcessStartInfo("/usr/bin/python3")
        {
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        start.ArgumentList.Add("-I");
        start.ArgumentList.Add(worker);
        foreach (var arg in args) start.ArgumentList.Add(arg);
        using var process = Process.Start(start) ?? throw new IOException("Could not start Main10 probe.");
        var output = process.StandardOutput.BaseStream.CopyToAsync(Stream.Null);
        var errors = process.StandardError.BaseStream.CopyToAsync(Stream.Null);
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
        timeout.CancelAfter(TimeSpan.FromSeconds(10));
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
            return false;
        }
        finally { await Task.WhenAll(output, errors).ConfigureAwait(false); }

        return process.ExitCode == 0;
    }

    private static string Number(int value) => value.ToString(CultureInfo.InvariantCulture);
}
