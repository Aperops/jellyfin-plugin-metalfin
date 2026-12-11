namespace Jellyfin.Plugin.MetalFin.Playback;

public sealed record EnhancementRequest(
    Guid itemId,
    string mediaSourceId,
    Guid userId,
    string deviceId,
    string playSessionId,
    string path,
    int videoStreamIndex,
    int audioStreamIndex,
    int inputWidth,
    int inputHeight,
    int outputWidth,
    int outputHeight,
    int frameRateNumerator,
    int frameRateDenominator,
    long runtimeTicks,
    int videoBitrate,
    int outputFrameRateNumerator,
    int outputFrameRateDenominator,
    string videoCodec = "h264",
    string videoMode = "sdr8")
{
    public Guid ItemId { get; } = itemId;
    public string MediaSourceId { get; } = mediaSourceId;
    public Guid UserId { get; } = userId;
    public string DeviceId { get; } = deviceId;
    public string PlaySessionId { get; init; } = playSessionId;
    public string Path { get; } = path;
    public int VideoStreamIndex { get; } = videoStreamIndex;
    public int AudioStreamIndex { get; } = audioStreamIndex;
    public int InputWidth { get; } = inputWidth;
    public int InputHeight { get; } = inputHeight;
    public int OutputWidth { get; } = outputWidth;
    public int OutputHeight { get; } = outputHeight;
    public int FrameRateNumerator { get; } = frameRateNumerator;
    public int FrameRateDenominator { get; } = frameRateDenominator;
    public long RuntimeTicks { get; } = runtimeTicks;
    public int VideoBitrate { get; } = videoBitrate;
    public int OutputFrameRateNumerator { get; } = outputFrameRateNumerator;
    public int OutputFrameRateDenominator { get; } = outputFrameRateDenominator;
    public string VideoCodec { get; } = videoCodec;

    public string VideoMode { get; } = videoMode;
    internal Rendition Rendition => Rendition.FromMode(VideoMode);
    public bool EnableTrickplay { get; init; }

    internal const int AudioBitrate = 192_000;

    internal long RequiredBandwidth => BandwidthFor(VideoBitrate, AudioStreamIndex >= 0);

    internal static long BandwidthFor(int videoBitrate, bool includesAudio)
        => ((videoBitrate + (includesAudio ? (long)AudioBitrate : 0)) * 6 + 4) / 5;

    public override string ToString() => nameof(EnhancementRequest);
}
