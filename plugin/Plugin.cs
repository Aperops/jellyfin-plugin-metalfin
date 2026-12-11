using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;

namespace Jellyfin.Plugin.MetalFin;

public sealed class Plugin : BasePlugin<PluginConfiguration>
{
    public Plugin(IApplicationPaths applicationPaths, IXmlSerializer serializer)
        : base(applicationPaths, serializer)
    {
        Instance = this;
    }

    public static Plugin? Instance { get; private set; }

    public override string Name => "MetalFin";

    public override Guid Id { get; } = new("13788adf-44ce-459a-a2c4-5b850dfb5c84");

    public override string Description => "Real-time Metal/MetalFX upscaling, 60 fps frame interpolation, 10-bit HEVC Main 10, and optional SDR-to-HDR10 enhancement on Apple Silicon.";
}

public sealed class PluginConfiguration : BasePluginConfiguration
{
    public bool Enabled { get; set; }

    public bool EnableSdrToHdr10 { get; set; }

    public bool Enable8BitToMain10 { get; set; }

    public bool EnableStartupDiagnostics { get; set; }

    public Guid[] AllowedUserIds { get; set; } = [];

    public string[] AllowedDeviceIds { get; set; } = [];

    public VerifiedMain10Device[] VerifiedMain10Devices { get; set; } = [];

    public string ClientName { get; set; } = "Hills";

    public string ClientVersion { get; set; } = string.Empty;

    public int VideoBitrate480To720 { get; set; } = 3_000_000;

    public int VideoBitrate720To1080 { get; set; } = 5_000_000;
}

// Some Hills versions report HEVC HLS support but omit Main10 and display range.
// Configure only the formats tested on this device, app version and display.
public sealed class VerifiedMain10Device
{
    public string DeviceId { get; set; } = string.Empty;
    public string ClientVersion { get; set; } = string.Empty;
    public bool Sdr10 { get; set; }
    public bool Hdr10 { get; set; }
    public bool Hlg { get; set; }

    internal bool Supports(string device, string? version, string mode) =>
        !string.IsNullOrWhiteSpace(version) && string.Equals(ClientVersion, version, StringComparison.Ordinal)
        && string.Equals(DeviceId, device, StringComparison.Ordinal)
        && (mode switch { "sdr10" => Sdr10, "pq10" => Hdr10, "hlg10" => Hlg, _ => false });
}
