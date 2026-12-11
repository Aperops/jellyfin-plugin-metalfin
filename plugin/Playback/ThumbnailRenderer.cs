using System.Diagnostics;
using System.Globalization;

namespace Jellyfin.Plugin.MetalFin.Playback;

internal sealed class ThumbnailRenderer(Func<string?> ffmpegPath)
{
    internal const int MaxImageBytes = 256 * 1024;
    private readonly SemaphoreSlim _encoder = new(1);

    public async Task<byte[]?> RenderAsync(
        string path, int streamIndex, string mode, int width, int height, long positionMilliseconds, CancellationToken ct)
    {
        var executable = ffmpegPath();
        if (string.IsNullOrEmpty(executable) || !Path.IsPathFullyQualified(executable) || !File.Exists(executable)
            || !Path.IsPathFullyQualified(path) || !File.Exists(path)
            || streamIndex < 0 || !await _encoder.WaitAsync(TimeSpan.FromSeconds(1), ct).ConfigureAwait(false))
            return null;

        try
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(5));
            return await EncodeAsync(executable, path, streamIndex, mode, width, height, positionMilliseconds, timeout.Token)
                .ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (!ct.IsCancellationRequested)
        {
            throw new TimeoutException("Thumbnail encoder timed out.");
        }
        finally { _encoder.Release(); }
    }

    private static async Task<byte[]?> EncodeAsync(
        string executable, string path, int streamIndex, string mode, int width, int height, long positionMilliseconds, CancellationToken ct)
    {
        var filter = FormattableString.Invariant(
            $"scale=w={width}:h={height}:flags=bicubic:force_original_aspect_ratio=decrease:force_divisible_by=2:reset_sar=1");
        var hdrTransfer = mode switch
        {
            "pq10" => "smpte2084",
            "hlg10" => "arib-std-b67",
            _ => null
        };
        if (hdrTransfer is not null)
        {
            // Tone map in linear BT.709 RGB with a 100 nit reference white.
            // The fixed peak covers the full PQ signal and keeps adjacent previews consistent.
            filter += $",zscale=pin=bt2020:min=bt2020nc:tin={hdrTransfer}:rin=limited:p=bt2020:t=linear:npl=100"
                + ",format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=mobius:desat=2:peak=100"
                // Use the usual full-range JPEG YCbCr matrix with BT.709 primaries and transfer.
                + ",zscale=p=bt709:t=bt709:m=smpte170m:r=full,format=yuv420p";
        }
        else
        {
            if (mode == "sdr10") filter += ":in_color_matrix=bt709:in_range=limited";
            filter += ":out_color_matrix=bt601:out_range=full,format=yuvj420p";
        }
        filter += FormattableString.Invariant($",pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1");

        var info = new ProcessStartInfo("/usr/bin/nice")
        {
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        foreach (var arg in new[]
        {
            "-n", "10", executable, "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror",
            "-filter_threads", "1", "-threads", "1", "-max_pixels", "16777216",
            "-ss", (positionMilliseconds / 1000m).ToString("0.###", CultureInfo.InvariantCulture),
            "-protocol_whitelist", "file",
            "-format_whitelist", "mov,matroska,webm,mpegts,mpeg,avi,asf,flv,ogg,m4v,mpegvideo",
            "-i", path, "-map", FormattableString.Invariant($"0:{streamIndex}"),
            "-vf", filter, "-map_metadata", "-1", "-an", "-sn", "-dn",
            "-frames:v", "1", "-c:v", "mjpeg", "-threads:v", "1", "-color_range", "pc",
            "-q:v", "4", "-f", "image2pipe", "pipe:1"
        })
            info.ArgumentList.Add(arg);

        ct.ThrowIfCancellationRequested();
        using var process = Process.Start(info) ?? throw new IOException("Could not start the thumbnail encoder.");
        var drain = process.StandardError.BaseStream.CopyToAsync(Stream.Null);
        try
        {
            using var image = new MemoryStream();
            var buffer = new byte[8192];
            var output = process.StandardOutput.BaseStream;
            int count;
            while ((count = await output.ReadAsync(buffer, ct).ConfigureAwait(false)) != 0)
            {
                if (image.Length + count > MaxImageBytes) throw new IOException("Thumbnail exceeded its size limit.");
                image.Write(buffer, 0, count);
            }
            await process.WaitForExitAsync(ct).ConfigureAwait(false);
            if (process.ExitCode != 0) throw new IOException($"Thumbnail encoder exited with status {process.ExitCode}.");
            var bytes = image.ToArray();
            return bytes.Length > 4 && bytes[0] == 0xff && bytes[1] == 0xd8 && bytes[^2] == 0xff && bytes[^1] == 0xd9
                ? bytes
                : null;
        }
        finally
        {
            if (!process.HasExited)
            {
                try { ProcessTermination.KillTree(process); }
                catch (InvalidOperationException) { }
                await process.WaitForExitAsync().ConfigureAwait(false);
            }
            await drain.ConfigureAwait(ConfigureAwaitOptions.SuppressThrowing);
        }
    }
}
