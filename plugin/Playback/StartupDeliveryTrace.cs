using System.Diagnostics;
using Microsoft.AspNetCore.Mvc.Controllers;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;

namespace Jellyfin.Plugin.MetalFin.Playback;

// Restrict device-test traces to playlists and the first six media segments.
// Request numbers correlate callback events without recording URLs, tickets, IPs or media names.
public sealed class StartupDeliveryTrace(ILogger<StartupDeliveryTrace> log) : IAsyncActionFilter
{
    private static long _nextRequest;

    public async Task OnActionExecutionAsync(ActionExecutingContext context, ActionExecutionDelegate next)
    {
        if (Plugin.Instance?.Configuration.EnableStartupDiagnostics != true
            || context.ActionDescriptor is not ControllerActionDescriptor action)
        {
            await next().ConfigureAwait(false);
            return;
        }

        var endpoint = action.MethodInfo.Name;
        int? segment = null;
        if (endpoint == nameof(HlsController.Segment)
            && context.ActionArguments.TryGetValue("index", out var index) && index is int n && n is >= 0 and < 6)
            segment = n;
        else if (action.ControllerTypeInfo.AsType() == typeof(StartController) && endpoint == nameof(StartController.Master))
            endpoint = "StartMaster";
        else if (endpoint is not (nameof(HlsController.Master) or nameof(HlsController.Media)))
        {
            await next().ConfigureAwait(false);
            return;
        }

        var http = context.HttpContext;
        var number = Interlocked.Increment(ref _nextRequest);
        var started = Stopwatch.GetTimestamp();
        log.LogInformation("MetalFin startup request {Number} {Method} {Endpoint} segment {Segment}",
            number, http.Request.Method, endpoint, segment);
        http.Response.OnStarting(() =>
        {
            log.LogInformation("MetalFin startup headers {Number} status {Status} elapsed {ElapsedMs} ms",
                number, http.Response.StatusCode, Stopwatch.GetElapsedTime(started).TotalMilliseconds);
            return Task.CompletedTask;
        });
        http.Response.OnCompleted(() =>
        {
            log.LogInformation("MetalFin startup complete {Number} status {Status} aborted {Aborted} elapsed {ElapsedMs} ms",
                number, http.Response.StatusCode, http.RequestAborted.IsCancellationRequested,
                Stopwatch.GetElapsedTime(started).TotalMilliseconds);
            return Task.CompletedTask;
        });
        await next().ConfigureAwait(false);
    }
}
