using Jellyfin.Plugin.MetalFin.Playback;
using MediaBrowser.Controller;
using MediaBrowser.Controller.Plugins;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.DependencyInjection;

namespace Jellyfin.Plugin.MetalFin;

public sealed class PluginServiceRegistrator : IPluginServiceRegistrator
{
    public void RegisterServices(IServiceCollection services, IServerApplicationHost applicationHost)
    {
        services.AddSingleton<SessionStore>();
        services.AddSingleton<PlaybackOfferStore>();
        services.AddSingleton<ThumbnailAccess>();
        services.AddSingleton<MasterPlaylistBuilder>();
        services.AddHostedService<SessionMaintenance>();
        services.AddScoped<EnhancePlaybackInfo>();
        services.AddScoped<NativeTrickplay>();
        services.Configure<MvcOptions>(options =>
        {
            options.Filters.AddService<EnhancePlaybackInfo>();
            options.Filters.AddService<NativeTrickplay>();
        });
    }
}
