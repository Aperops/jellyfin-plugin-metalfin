#include <metal_stdlib>
using namespace metal;

constexpr sampler linearPixels(coord::pixel, address::clamp_to_edge, filter::linear);

float4 pack10(float4 sample) {
    // R16Unorm/RG16Unorm views expose the full word; P010 stores 10 MSBs.
    return clamp(round(sample * (65535.0f / 64.0f)), 0.0f, 1023.0f) * (64.0f / 65535.0f);
}

kernel void warpPlane(texture2d<float, access::sample> previous [[texture(0)]],
                      texture2d<float, access::sample> next [[texture(1)]],
                      texture2d<float, access::sample> forward [[texture(2)]],
                      texture2d<float, access::sample> backward [[texture(3)]],
                      texture2d<float, access::write> output [[texture(4)]],
                      constant float &phase [[buffer(0)]], constant uint &plane [[buffer(1)]],
                      constant uint &topLeft [[buffer(2)]], constant uint &is8Bit [[buffer(3)]],
                      uint2 grid [[thread_position_in_grid]]) {
    if (grid.x >= output.get_width() || grid.y >= output.get_height()) return;
    float2 pos = float2(grid) + 0.5f;
    float subsampling = plane == 0 ? 1.0f : 2.0f;
    // MPEG left-sited 4:2:0 chroma is co-sited with even luma columns.
    float2 luma = pos * subsampling - float2(plane ? 0.5f : 0.0f, plane && topLeft ? 0.5f : 0.0f);
    float2 a = luma, b = luma, f = 0, r = 0;
    for (int i = 0; i < 3; ++i) {
        // VideoToolbox places one vector, expressed in luma pixels, at
        // the center of each 16x16 block. Its grid may include padded blocks.
        f = forward.sample(linearPixels, a * 0.0625f).rg;
        r = backward.sample(linearPixels, b * 0.0625f).rg;
        a = luma - phase * f;
        b = luma - (1.0f - phase) * r;
    }
    float4 first = previous.sample(linearPixels, pos + (a - luma) / subsampling);
    float4 second = next.sample(linearPixels, pos + (b - luma) / subsampling);
    float errorA = length(f + backward.sample(linearPixels, (a + f) * 0.0625f).rg);
    float errorB = length(r + forward.sample(linearPixels, (b + r) * 0.0625f).rg);
    float weightA = (1.0f - phase) / (1.0f + errorA * errorA);
    float weightB = phase / (1.0f + errorB * errorB);
    float4 blended = mix(first, second, weightB / (weightA + weightB));
    output.write(is8Bit ? blended : pack10(blended), grid);
}

float4 cubicWeights(float t) {
    float t2 = t * t, t3 = t2 * t;
    return float4(-0.5f*t + t2 - 0.5f*t3, 1.f - 2.5f*t2 + 1.5f*t3,
                  0.5f*t + 2.f*t2 - 1.5f*t3, -0.5f*t2 + 0.5f*t3);
}

float4 fetch(texture2d<float, access::read> image, int2 location) {
    int2 limit = int2(image.get_width(), image.get_height()) - 1;
    return image.read(uint2(clamp(location, int2(0), limit)));
}

kernel void upscalePlane(texture2d<float, access::read> image [[texture(0)]],
                         texture2d<float, access::write> output [[texture(1)]],
                         constant uint &plane [[buffer(0)]],
                         constant uint &topLeft [[buffer(1)]],
                         uint2 grid [[thread_position_in_grid]]) {
    if (grid.x >= output.get_width() || grid.y >= output.get_height()) return;
    float2 ratio = float2(image.get_width(), image.get_height()) / float2(output.get_width(), output.get_height());
    float2 center = float2(plane ? 0.25f : 0.5f, plane && topLeft ? 0.25f : 0.5f);
    float2 src = (float2(grid) + center) * ratio - center;
    int2 base = int2(floor(src));
    float2 t = fract(src);
    float4 wx = cubicWeights(t.x), wy = cubicWeights(t.y);
    float4 value = 0;
    for (int y = 0; y < 4; ++y)
        for (int x = 0; x < 4; ++x)
            value += fetch(image, base + int2(x - 1, y - 1)) * (wx[x] * wy[y]);
    float4 a = fetch(image, base), b = fetch(image, base + int2(1, 0));
    float4 c = fetch(image, base + int2(0, 1)), d = fetch(image, base + 1);
    // Use local directional continuity to avoid interpolating across a strong
    // diagonal luma edge. For textures and shallow gradients keep cubic detail.
    if (plane == 0) {
        float ad = abs(a.r - d.r), bc = abs(b.r - c.r);
        float edge = smoothstep(0.015f, 0.12f, abs(ad - bc));
        float alongAD = t.x >= t.y ? a.r + (b.r-a.r)*t.x + (d.r-b.r)*t.y
                                    : a.r + (d.r-c.r)*t.x + (c.r-a.r)*t.y;
        float alongBC = t.x+t.y <= 1.f ? a.r+(b.r-a.r)*t.x+(c.r-a.r)*t.y
                                       : d.r+(c.r-d.r)*(1.f-t.x)+(b.r-d.r)*(1.f-t.y);
        value.r = mix(value.r, ad < bc ? alongAD : alongBC, edge);
    }
    // Bound cubic ringing to the enclosing samples, including HDR highlights.
    float4 lo = min(min(a,b),min(c,d)), hi = max(max(a,b),max(c,d));
    output.write(pack10(clamp(value, lo, hi)), grid);
}
