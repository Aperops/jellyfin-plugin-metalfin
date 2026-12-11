using MediaBrowser.Controller.Library;
using MediaBrowser.Controller.Trickplay;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

// Native HLS clients need not repeat the API credential on relative segment URLs.
// The random short-lived ticket grants access to one authorized playback rendition.
[ApiController]
[AllowAnonymous]
[Route("MetalFin/hls/{ticket}")]
[TypeFilter<StartupDeliveryTrace>]
[ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
public sealed partial class HlsController(
    SessionStore store,
    MasterPlaylistBuilder playlists,
    ThumbnailAccess access,
    ILogger<HlsController> log) : ControllerBase
{
    [HttpGet("master.m3u8"), HttpHead("master.m3u8")]
    public async Task<IActionResult> Master(string ticket, [FromQuery] bool enableTrickplay = false)
    {
        var session = store.Find(ticket);
        if (session is null) return NotFound();
        var playlist = await playlists.BuildAsync(ticket, session, User, enableTrickplay || session.Request.EnableTrickplay)
            .ConfigureAwait(false);
        return Content(playlist, "application/vnd.apple.mpegurl");
    }

    [HttpGet("video.m3u8"), HttpHead("video.m3u8")]
    public IActionResult Media(string ticket)
    {
        var session = store.Find(ticket);
        if (session is null) return NotFound();
        return Content(session.MediaPlaylist(), "application/vnd.apple.mpegurl");
    }

    [HttpGet("{index:int}.ts"), HttpHead("{index:int}.ts")]
    public async Task<IActionResult> Segment(string ticket, int index, CancellationToken ct)
    {
        var session = store.Find(ticket);
        if (session is null || index < 0 || index >= session.Count) return NotFound();
        if (HttpContext.Request.Method == "HEAD") { Response.ContentType = "video/mp2t"; return Ok(); }
        try
        {
            var headers = Request.Headers;
            var mayStart = index is 1 or 2
                && (!headers.ContainsKey("Range") || headers.Range.ToString().Equals("bytes=0-", StringComparison.OrdinalIgnoreCase))
                && !headers.Keys.Any(k => k.StartsWith("If-", StringComparison.OrdinalIgnoreCase));
            var bytes = await session.SegmentAsync(index, ct, mayStart ? StartResponse : null).ConfigureAwait(false);
            if (Response.HasStarted)
            {
                await Response.Body.WriteAsync(bytes, ct).ConfigureAwait(false);
                return new EmptyResult();
            }
            return File(bytes, "video/mp2t", enableRangeProcessing: true);
        }
        catch (Exception ex) when (Response.HasStarted)
        {
            // No complete representation exists on this stream. A clean end would
            // make a truncated or empty chunked response look successful.
            if (!ct.IsCancellationRequested)
                log.LogWarning("MetalFin segment {Index} interrupted after headers ({Type})", index, ex.GetType().Name);
            HttpContext.Abort();
            return new EmptyResult();
        }
        catch (OperationCanceledException) { return StatusCode(ct.IsCancellationRequested ? 499 : 410); }
        catch (Exception ex) when (ex is IOException or TimeoutException or System.ComponentModel.Win32Exception)
        {
            log.LogError("MetalFin segment {Index} failed ({Type}): {Reason}", index, ex.GetType().Name, ex.Message);
            return StatusCode(503);
        }

        async Task StartResponse()
        {
            Response.ContentType = "video/mp2t";
            await Response.StartAsync(ct).ConfigureAwait(false);
            await Response.Body.FlushAsync(ct).ConfigureAwait(false);
        }
    }
}
