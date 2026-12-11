using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Session;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed class SessionMaintenance(
    SessionStore store,
    PlaybackOfferStore offers,
    ISessionManager sessions,
    ILogger<SessionMaintenance> log) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        store.Initialize();
        sessions.PlaybackStopped += Stopped;
        sessions.PlaybackProgress += Progress;
        try
        {
            using var timer = new PeriodicTimer(TimeSpan.FromSeconds(15));
            while (await timer.WaitForNextTickAsync(stoppingToken).ConfigureAwait(false))
            {
                offers.Sweep();
                await store.SweepAsync().ConfigureAwait(false);
            }
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested) { }
        finally
        {
            sessions.PlaybackStopped -= Stopped;
            sessions.PlaybackProgress -= Progress;
            offers.RemoveAll();
            await store.StopAllAsync().ConfigureAwait(false);
        }
    }

    private void Progress(object? sender, PlaybackProgressEventArgs args) =>
        store.KeepAlive(args.DeviceId, args.PlaySessionId);

    private async void Stopped(object? sender, PlaybackStopEventArgs args)
    {
        try
        {
            await store.StopPlaybackAsync(args.DeviceId, args.PlaySessionId, args.Item?.Id ?? args.MediaInfo?.Id, args.Session?.UserId)
                .ConfigureAwait(false);
        }
        catch (Exception ex) { log.LogError("Could not release stopped MetalFin playback ({Type})", ex.GetType().Name); }
    }
}
