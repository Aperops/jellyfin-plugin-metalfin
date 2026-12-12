#import <Foundation/Foundation.h>
#import "hills-p010.h"
#import "hills-hevc.h"
#import <CoreImage/CoreImage.h>
#import <Metal/Metal.h>
#import <MetalFX/MetalFX.h>
#import <VideoToolbox/VideoToolbox.h>
#include <errno.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const OSType NV12 = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
static const OSType P010 = kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange;
typedef enum { SDR8, SDR10, PQ10, HLG10 } VideoMode;

enum { MaxPhases = 4, InputSlots = 3, OutputSlots = 2 };

typedef struct {
    uint32_t numerator;
    uint32_t denominator;
} Rate;

typedef struct {
    int width;
    int height;
    int outWidth;
    int outHeight;
    uint32_t maxOutputFrames;
    VideoMode mode;
    uint32_t bitrate;
    uint32_t keyInterval;
    const char *staticSEI;
    const char *chromaLocation;
    Rate inRate;
    Rate outRate;
} Options;

static void fail(int status, const char *format, ...) __attribute__((noreturn, format(printf, 2, 3)));

static void fail(int status, const char *format, ...) {
    va_list args;
    va_start(args, format);
    fputs("jellyfin-metalfin-vt: ", stderr);
    vfprintf(stderr, format, args);
    fputc('\n', stderr);
    va_end(args);
    exit(status);
}

static void usage(FILE *stream) {
    fputs("usage: jellyfin-metalfin-vt --width W --height H --out-width W --out-height H "
          "--in-fps NUM/DEN --out-fps NUM/DEN [--max-output-frames N] [--video-mode sdr10|pq10|hlg10] [--chroma-location left|topleft]\n"
          "Reads and writes limited-range NV12 (default) or P010LE (10 bit). Prefix --probe for a synthetic device check.\n"
          "For Main 10 HEVC output add --hevc-bitrate BPS --keyint FRAMES [--hdr-sei-hex PREFIX_NAL].\n", stream);
}

static uint32_t positive(const char *text, char **end, uint32_t maximum) {
    errno = 0;
    unsigned long result = strtoul(text, end, 10);
    if (*text < '0' || *text > '9' || errno || result == 0 || result > maximum) {
        fail(2, "invalid value '%s'", text);
    }
    return (uint32_t)result;
}

static uint64_t gcd(uint64_t first, uint64_t second) {
    while (second != 0) {
        uint64_t remainder = first % second;
        first = second;
        second = remainder;
    }
    return first;
}

static Rate rate(const char *text) {
    char *end;
    uint32_t numerator = positive(text, &end, 1000000);
    uint32_t denominator = *end == '/' ? positive(end + 1, &end, 1000000) : 1;
    if (*end || numerator < denominator || numerator > 120 * denominator) {
        fail(2, "invalid rate '%s' (expected a rate from 1 to 120 fps)", text);
    }
    uint32_t divisor = (uint32_t)gcd(numerator, denominator);
    return (Rate){numerator / divisor, denominator / divisor};
}

static int dimension(const char *text) {
    char *end;
    uint32_t result = positive(text, &end, 8192);
    if (*end || result % 2 != 0) {
        fail(2, "invalid dimension '%s' (4:2:0 requires an even dimension)", text);
    }
    return (int)result;
}

static Options options(int argc, char **argv) {
    Options result = {0};
    for (int i = 1; i < argc; i += 2) {
        const char *name = argv[i];
        const char *text = i + 1 < argc ? argv[i + 1] : NULL;
        if (!text) {
            fail(2, "missing argument for %s", name);
        }
        if (!strcmp(name, "--width") && !result.width) {
            result.width = dimension(text);
        } else if (!strcmp(name, "--height") && !result.height) {
            result.height = dimension(text);
        } else if (!strcmp(name, "--out-width") && !result.outWidth) {
            result.outWidth = dimension(text);
        } else if (!strcmp(name, "--out-height") && !result.outHeight) {
            result.outHeight = dimension(text);
        } else if (!strcmp(name, "--max-output-frames") && !result.maxOutputFrames) {
            char *end;
            result.maxOutputFrames = positive(text, &end, UINT32_MAX);
            if (*end) {
                fail(2, "invalid output frame limit");
            }
        } else if (!strcmp(name, "--hevc-bitrate") && !result.bitrate) {
            char *end;
            result.bitrate = positive(text, &end, 20000000);
            if (*end) fail(2, "invalid HEVC bitrate");
        } else if (!strcmp(name, "--keyint") && !result.keyInterval) {
            char *end;
            result.keyInterval = positive(text, &end, 600);
            if (*end) fail(2, "invalid HEVC key interval");
        } else if (!strcmp(name, "--hdr-sei-hex") && !result.staticSEI) {
            result.staticSEI = text;
        } else if (!strcmp(name, "--chroma-location") && !result.chromaLocation) {
            if (strcmp(text, "left") && strcmp(text, "topleft")) fail(2, "unsupported chroma location '%s'", text);
            result.chromaLocation = text;
        } else if (!strcmp(name, "--video-mode") && result.mode == SDR8) {
            if (!strcmp(text, "sdr10")) result.mode = SDR10;
            else if (!strcmp(text, "pq10")) result.mode = PQ10;
            else if (!strcmp(text, "hlg10")) result.mode = HLG10;
            else fail(2, "unknown video mode '%s'", text);
        } else if (!strcmp(name, "--in-fps") && !result.inRate.numerator) {
            result.inRate = rate(text);
        } else if (!strcmp(name, "--out-fps") && !result.outRate.numerator) {
            result.outRate = rate(text);
        } else {
            fail(2, "unknown or repeated argument %s", name);
        }
    }
    if (!result.width || !result.height || !result.outWidth || !result.outHeight ||
        !result.inRate.numerator || !result.outRate.numerator) {
        usage(stderr);
        fail(2, "all options are required");
    }

    if ((result.bitrate != 0) != (result.keyInterval != 0) || (result.bitrate && result.mode == SDR8)) {
        fail(2, "HEVC requires P010, bitrate and key interval");
    }
    if (result.staticSEI && (!result.bitrate || result.mode < PQ10)) fail(2, "HDR SEI requires an HDR HEVC mode");
    if (result.chromaLocation && result.mode == SDR8) fail(2, "--chroma-location requires a 10-bit mode");
    int aspectDelta = abs(result.width * result.outHeight - result.height * result.outWidth);
    if (result.outWidth < result.width || result.outHeight < result.height ||
        result.outWidth > 2 * result.width || result.outHeight > 2 * result.height ||
        aspectDelta > MAX(result.width, result.height)) {
        fail(2, "output must keep or upscale the input by up to 2x and preserve aspect ratio within one pixel");
    }

    uint64_t inputPeriod = (uint64_t)result.inRate.denominator * result.outRate.numerator;
    uint64_t outputPeriod = (uint64_t)result.outRate.denominator * result.inRate.numerator;
    if (inputPeriod <= outputPeriod || inputPeriod > MaxPhases * outputPeriod) {
        fail(2, "output rate must exceed the input rate by at most %d times", MaxPhases);
    }
    return result;
}

static uint8_t hexDigit(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    fail(2, "invalid static HEVC SEI hex digit");
}

// Accept one escaped Annex B prefix SEI with mastering-display and/or light
// metadata only. Bound sizes and reject nested start codes and trailing NALs.
static NSData *parseStaticSEI(const char *hex) {
    if (!hex) return nil;
    size_t count = strlen(hex);
    if (count < 18 || count > 256 || count % 2) fail(2, "invalid HDR SEI length");
    uint8_t nal[128], rbsp[128];
    size_t size = count / 2, rbspSize = 0;
    for (size_t i = 0; i < size; ++i) nal[i] = (hexDigit(hex[i*2]) << 4) | hexDigit(hex[i*2+1]);
    const uint8_t prefix[] = {0, 0, 0, 1, 0x4e, 1};
    if (memcmp(nal, prefix, sizeof(prefix))) fail(2, "expected HEVC prefix SEI");
    unsigned zeros = 0;
    for (size_t i = sizeof(prefix); i < size; ++i) {
        uint8_t value = nal[i];
        if (zeros >= 2 && value <= 3) {
            if (value != 3 || i + 1 == size || nal[i+1] > 3) fail(2, "invalid HDR SEI escaping");
            zeros = 0;
            continue;
        }
        rbsp[rbspSize++] = value;
        zeros = value == 0 ? zeros + 1 : 0;
    }
    if (rbspSize < 3 || rbsp[rbspSize-1] != 0x80) fail(2, "invalid HDR SEI trailing bits");
    unsigned seen = 0;
    for (size_t i = 0; i < rbspSize-1;) {
        if (rbspSize-1-i < 2) fail(2, "truncated HDR SEI");
        uint8_t kind = rbsp[i++], length = rbsp[i++];
        unsigned flag = kind == 137 && length == 24 ? 1 : kind == 144 && length == 4 ? 2 : 0;
        if (!flag || (seen & flag) || length > rbspSize-1-i) fail(2, "invalid HDR SEI payload");
        seen |= flag;
        i += length;
    }
    return [NSData dataWithBytes:nal length:size];
}

static CFStringRef primaries(VideoMode mode) {
    return mode >= PQ10 ? kCVImageBufferColorPrimaries_ITU_R_2020 : kCVImageBufferColorPrimaries_ITU_R_709_2;
}

static CFStringRef matrix(VideoMode mode) {
    return mode >= PQ10 ? kCVImageBufferYCbCrMatrix_ITU_R_2020 : kCVImageBufferYCbCrMatrix_ITU_R_709_2;
}

static CFStringRef transfer(VideoMode mode) {
    if (mode == PQ10) return kCVImageBufferTransferFunction_SMPTE_ST_2084_PQ;
    if (mode == HLG10) return kCVImageBufferTransferFunction_ITU_R_2100_HLG;
    return kCVImageBufferTransferFunction_ITU_R_709_2;
}

static void markColor(CVPixelBufferRef buffer, Options opts) {
    VideoMode mode = opts.mode;
    OSType format = CVPixelBufferGetPixelFormatType(buffer);
    CVBufferSetAttachment(buffer, kCVImageBufferColorPrimariesKey, primaries(mode), kCVAttachmentMode_ShouldPropagate);
    CVBufferSetAttachment(buffer, kCVImageBufferTransferFunctionKey,
        transfer(mode),
        kCVAttachmentMode_ShouldPropagate);
    if (format == NV12 || format == P010) {
        CVBufferSetAttachment(buffer, kCVImageBufferYCbCrMatrixKey, matrix(mode), kCVAttachmentMode_ShouldPropagate);
    }
    if (format == P010) {
        CFStringRef site = opts.chromaLocation && !strcmp(opts.chromaLocation, "topleft")
            ? kCVImageBufferChromaLocation_TopLeft : kCVImageBufferChromaLocation_Left;
        CVBufferSetAttachment(buffer, kCVImageBufferChromaLocationTopFieldKey, site, kCVAttachmentMode_ShouldPropagate);
    }
}

static CVPixelBufferRef pixels(int width, int height, OSType format, NSDictionary *requirements, Options opts) CF_RETURNS_RETAINED {
    NSMutableDictionary *attrs = requirements ? [requirements mutableCopy] : [NSMutableDictionary new];
    attrs[(id)kCVPixelBufferIOSurfacePropertiesKey] = @{};
    attrs[(id)kCVPixelBufferMetalCompatibilityKey] = @YES;
    attrs[(id)kCVPixelBufferPixelFormatTypeKey] = @(format);
    attrs[(id)kCVPixelBufferWidthKey] = @(width);
    attrs[(id)kCVPixelBufferHeightKey] = @(height);
    CVPixelBufferRef buffer = NULL;
    CVReturn status = CVPixelBufferCreate(NULL, width, height, format, (__bridge CFDictionaryRef)attrs, &buffer);
    if (status != kCVReturnSuccess) {
        fail(3, "cannot allocate %dx%d pixel buffer (%d)", width, height, status);
    }
    markColor(buffer, opts);
    return buffer;
}

static void planeCopy(CVPixelBufferRef buffer, uint8_t *packed, size_t width, BOOL loading) {
    CVPixelBufferLockFlags flags = loading ? 0 : kCVPixelBufferLock_ReadOnly;
    CVReturn status = CVPixelBufferLockBaseAddress(buffer, flags);
    if (status != kCVReturnSuccess) {
        fail(3, "cannot map planar pixel buffer (%d)", status);
    }
    for (size_t plane = 0; plane < 2; ++plane) {
        uint8_t *data = CVPixelBufferGetBaseAddressOfPlane(buffer, plane);
        size_t height = CVPixelBufferGetHeightOfPlane(buffer, plane);
        size_t stride = CVPixelBufferGetBytesPerRowOfPlane(buffer, plane);
        if (stride == width) {
            if (loading) {
                memcpy(data, packed, width * height);
            } else {
                memcpy(packed, data, width * height);
            }
            packed += width * height;
            continue;
        }
        for (size_t row = 0; row < height; ++row) {
            if (loading) {
                memcpy(data, packed, width);
            } else {
                memcpy(packed, data, width);
            }
            data += stride;
            packed += width;
        }
    }
    CVPixelBufferUnlockBaseAddress(buffer, flags);
}

static BOOL readFrame(uint8_t *packed, size_t length) {
    for (size_t position = 0; position < length;) {
        ssize_t count = read(STDIN_FILENO, packed + position, length - position);
        if (count > 0) {
            position += (size_t)count;
        } else if (count == 0) {
            if (position == 0) {
                return NO;
            }
            fail(4, "truncated input frame: expected %zu bytes, received %zu", length, position);
        } else if (errno != EINTR) {
            fail(4, "read error: %s", strerror(errno));
        }
    }
    return YES;
}

static void writeAll(const uint8_t *packed, size_t length) {
    for (size_t position = 0; position < length;) {
        ssize_t count = write(STDOUT_FILENO, packed + position, length - position);
        if (count > 0) {
            position += (size_t)count;
        } else if (count == 0 || errno != EINTR) {
            fail(4, "write error: %s", count == 0 ? "no progress" : strerror(errno));
        }
    }
}

// Padding and the right-edge crop must never appear in packed output.
static void writeFrame(CVPixelBufferRef buffer, uint8_t *scratch, size_t width) {
    if (CVPixelBufferGetBytesPerRowOfPlane(buffer, 0) != width ||
        CVPixelBufferGetBytesPerRowOfPlane(buffer, 1) != width) {
        planeCopy(buffer, scratch, width, NO);
        writeAll(scratch, width * CVPixelBufferGetHeight(buffer) * 3 / 2);
        return;
    }
    CVReturn status = CVPixelBufferLockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
    if (status != kCVReturnSuccess) {
        fail(3, "cannot map planar output (%d)", status);
    }
    for (size_t plane = 0; plane < 2; ++plane) {
        writeAll(CVPixelBufferGetBaseAddressOfPlane(buffer, plane),
                 width * CVPixelBufferGetHeightOfPlane(buffer, plane));
    }
    CVPixelBufferUnlockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
}

static VTFrameProcessorFrame *frame(CVPixelBufferRef buffer, CMTime timestamp) {
    VTFrameProcessorFrame *result = [[VTFrameProcessorFrame alloc] initWithBuffer:buffer presentationTimeStamp:timestamp];
    if (!result) {
        fail(3, "VideoToolbox rejected a frame buffer or timestamp");
    }
    return result;
}

static void process(VTFrameProcessor *processor, id<VTFrameProcessorParameters> parameters, const char *stage) {
    NSError *error = nil;
    if (!parameters || ![processor processWithParameters:parameters error:&error]) {
        fail(3, "%s failed: %s", stage, error.localizedDescription.UTF8String ?: "invalid parameters");
    }
}

static VTFrameProcessor *startProcessor(id<VTFrameProcessorConfiguration> config, const char *stage) {
    VTFrameProcessor *processor = [VTFrameProcessor new];
    NSError *error = nil;
    if (!config || ![processor startSessionWithConfiguration:config error:&error]) {
        fprintf(stderr, "jellyfin-metalfin-vt: %s unavailable: %s\n",
                stage, error.localizedDescription.UTF8String ?: "unsupported configuration");
        return nil;
    }
    return processor;
}

typedef struct {
    __strong VTFrameProcessor *native;
    __strong id<MTLFXSpatialScaler> metal;
    __strong id<MTLCommandQueue> queue;
    __strong id<MTLTexture> rgbIn;
    __strong id<MTLTexture> rgbOut;
    __strong id<MTLTexture> rgbShared;
    __strong CIContext *imageContext;
    CVPixelBufferRef outputs[OutputSlots];
    __strong dispatch_group_t outputBusy[OutputSlots];
    __strong dispatch_queue_t writer;
    __strong dispatch_queue_t scaling;
    size_t nextOutput;
    uint8_t *writeScratch;
    CVPixelBufferRef paddedInput;
    CVPixelBufferRef bgra;
    CVMetalTextureCacheRef textureCache;
    CVMetalTextureRef sharedTexture;
    VTPixelTransferSessionRef pixelTransfer;
    __strong HillsP010Processor *p010;
    __strong id heldOutput;
    uint64_t heldInputIndex;
    uint64_t scaledFrames;
    __strong HillsHEVCEncoder *hevc;
    CGColorSpaceRef bt709;
    BOOL passthrough;
} Upscaler;

static id<MTLTexture> privateTexture(id<MTLDevice> device, int width, int height, MTLTextureUsage usage) {
    MTLTextureDescriptor *descriptor = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatBGRA8Unorm
                                                                                                width:width
                                                                                               height:height
                                                                                            mipmapped:NO];
    descriptor.storageMode = MTLStorageModePrivate;
    descriptor.usage = usage;
    return [device newTextureWithDescriptor:descriptor];
}

static void initializeMetal(Upscaler *scaler, Options opts) {
    id<MTLDevice> device = MTLCreateSystemDefaultDevice();
    if (!device || ![MTLFXSpatialScalerDescriptor supportsDevice:device]) {
        fail(3, "MetalFX Spatial is unavailable");
    }
    MTLFXSpatialScalerDescriptor *descriptor = [MTLFXSpatialScalerDescriptor new];
    descriptor.inputWidth = opts.width;
    descriptor.inputHeight = opts.height;
    descriptor.outputWidth = opts.outWidth;
    descriptor.outputHeight = opts.outHeight;
    descriptor.colorTextureFormat = MTLPixelFormatBGRA8Unorm;
    descriptor.outputTextureFormat = MTLPixelFormatBGRA8Unorm;
    descriptor.colorProcessingMode = MTLFXSpatialScalerColorProcessingModePerceptual;
    scaler->metal = [descriptor newSpatialScalerWithDevice:device];
    scaler->queue = [device newCommandQueue];
    scaler->imageContext = [CIContext contextWithMTLDevice:device options:@{kCIContextCacheIntermediates: @NO}];
    scaler->bt709 = CGColorSpaceCreateWithName(kCGColorSpaceITUR_709);
    if (!scaler->metal || !scaler->queue || !scaler->imageContext || !scaler->bt709) {
        fail(3, "cannot initialize MetalFX Spatial");
    }

    scaler->rgbIn = privateTexture(device, opts.width, opts.height, scaler->metal.colorTextureUsage | MTLTextureUsageRenderTarget | MTLTextureUsageShaderWrite);
    scaler->rgbOut = privateTexture(device, opts.outWidth, opts.outHeight, scaler->metal.outputTextureUsage);
    scaler->bgra = pixels(opts.outWidth, opts.outHeight, kCVPixelFormatType_32BGRA, nil, opts);
    CVReturn cacheStatus = CVMetalTextureCacheCreate(NULL, NULL, device, NULL, &scaler->textureCache);
    if (!scaler->rgbIn || !scaler->rgbOut || cacheStatus != kCVReturnSuccess) {
        fail(3, "cannot allocate MetalFX textures or texture cache");
    }
    CVReturn textureStatus = CVMetalTextureCacheCreateTextureFromImage(NULL, scaler->textureCache, scaler->bgra, NULL,
        MTLPixelFormatBGRA8Unorm, opts.outWidth, opts.outHeight, 0, &scaler->sharedTexture);
    if (textureStatus != kCVReturnSuccess) {
        fail(3, "cannot share MetalFX output with VideoToolbox (%d)", textureStatus);
    }
    scaler->rgbShared = CVMetalTextureGetTexture(scaler->sharedTexture);
    OSStatus transferStatus = VTPixelTransferSessionCreate(NULL, &scaler->pixelTransfer);
    if (!scaler->rgbShared || transferStatus != noErr) {
        fail(3, "cannot create VideoToolbox pixel transfer (%d)", transferStatus);
    }
    if (VTSessionSetProperty(scaler->pixelTransfer, kVTPixelTransferPropertyKey_DestinationColorPrimaries, primaries(opts.mode)) ||
        VTSessionSetProperty(scaler->pixelTransfer, kVTPixelTransferPropertyKey_DestinationTransferFunction, transfer(opts.mode)) ||
        VTSessionSetProperty(scaler->pixelTransfer, kVTPixelTransferPropertyKey_DestinationYCbCrMatrix, matrix(opts.mode))) {
        fail(3, "cannot configure output color conversion");
    }
    for (size_t i = 0; i < OutputSlots; ++i) {
        scaler->outputs[i] = pixels(opts.outWidth, opts.outHeight, NV12, nil, opts);
    }
}

static VTLowLatencySuperResolutionScalerConfiguration *nativeScaleConfig(int width, int height, int outWidth, int outHeight) {
    if (!VTLowLatencySuperResolutionScalerConfiguration.isSupported) {
        return nil;
    }
    for (NSNumber *factor in [VTLowLatencySuperResolutionScalerConfiguration supportedScaleFactorsForFrameWidth:width frameHeight:height]) {
        float scale = factor.floatValue;
        if (width * scale != outWidth || height * scale != outHeight) {
            continue;
        }
        VTLowLatencySuperResolutionScalerConfiguration *config = [[VTLowLatencySuperResolutionScalerConfiguration alloc]
            initWithFrameWidth:width frameHeight:height scaleFactor:scale];
        if ([config.frameSupportedPixelFormats containsObject:@(NV12)]) {
            return config;
        }
    }
    return nil;
}

static void initializeUpscaler(Upscaler *scaler, Options opts, BOOL useMetalNV12) {
    scaler->passthrough = (opts.outWidth == opts.width && opts.outHeight == opts.height);
    if (opts.mode != SDR8) {
        scaler->p010 = [[HillsP010Processor alloc] initWithWidth:opts.width height:opts.height
                                                    topLeft:opts.chromaLocation && !strcmp(opts.chromaLocation, "topleft")
                                                       nv12:NO];
        if (scaler->hevc) return;
        for (size_t i = 0; i < OutputSlots; ++i) {
            scaler->outputs[i] = pixels(opts.outWidth, opts.outHeight, P010, nil, opts);
        }
        return;
    }
    if (scaler->passthrough) {
        if (useMetalNV12) {
            scaler->p010 = [[HillsP010Processor alloc] initWithWidth:opts.width height:opts.height
                                                        topLeft:NO nv12:YES];
        }
        return;
    }
    int nativeWidth = opts.width;
    int nativeOutWidth = opts.outWidth;
    VTLowLatencySuperResolutionScalerConfiguration *config = nativeScaleConfig(
        nativeWidth, opts.height, nativeOutWidth, opts.outHeight);

    // NV12 requires even widths. A 1.5x upscale of 854x480 is 1281x720.
    // Extend the right edge by two input columns for a 1284x720 surface,
    // then keep the leftmost 1280 columns. Only one column of the nominal
    // 1281-column picture is omitted and the image is never stretched.
    if (!config && opts.height * 3 == opts.outHeight * 2 && opts.width * 3 == opts.outWidth * 2 + 2) {
        nativeWidth += 2;
        nativeOutWidth += 4;
        config = nativeScaleConfig(nativeWidth, opts.height, nativeOutWidth, opts.outHeight);
    }

    if (config) {
        scaler->native = startProcessor(config, "VideoToolbox super-resolution");
    }
    if (!scaler->native) {
        initializeMetal(scaler, opts);
        return;
    }

    for (size_t i = 0; i < OutputSlots; ++i) {
        scaler->outputs[i] = pixels(nativeOutWidth, opts.outHeight, NV12, config.destinationPixelBufferAttributes, opts);
    }
    if (nativeWidth != opts.width) {
        scaler->paddedInput = pixels(nativeWidth, opts.height, NV12, config.sourcePixelBufferAttributes, opts);
        fprintf(stderr, "jellyfin-metalfin-vt: VideoToolbox super-resolution pads %d to %d columns and crops %d to %d\n",
            opts.width, nativeWidth, nativeOutWidth, opts.outWidth);
    }
}

static void extendRightEdge(CVPixelBufferRef source, CVPixelBufferRef destination) {
    CVReturn status = CVPixelBufferLockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
    if (status != kCVReturnSuccess) {
        fail(3, "cannot map source for edge padding (%d)", status);
    }
    status = CVPixelBufferLockBaseAddress(destination, 0);
    if (status != kCVReturnSuccess) {
        CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
        fail(3, "cannot map destination for edge padding (%d)", status);
    }
    size_t width = CVPixelBufferGetWidth(source);
    for (size_t plane = 0; plane < 2; ++plane) {
        const uint8_t *input = CVPixelBufferGetBaseAddressOfPlane(source, plane);
        uint8_t *output = CVPixelBufferGetBaseAddressOfPlane(destination, plane);
        size_t inputStride = CVPixelBufferGetBytesPerRowOfPlane(source, plane);
        size_t outputStride = CVPixelBufferGetBytesPerRowOfPlane(destination, plane);
        size_t height = CVPixelBufferGetHeightOfPlane(source, plane);
        for (size_t row = 0; row < height; ++row) {
            memcpy(output, input, width);
            // Replicate a luma sample, or the last interleaved Cb/Cr pair.
            output[width] = input[width - (plane == 0 ? 1 : 2)];
            output[width + 1] = input[width - 1];
            input += inputStride;
            output += outputStride;
        }
    }
    CVPixelBufferUnlockBaseAddress(destination, 0);
    CVPixelBufferUnlockBaseAddress(source, kCVPixelBufferLock_ReadOnly);
}

static void upscale(Upscaler *scaler, CVPixelBufferRef input, CVPixelBufferRef destination, CMTime timestamp) {
    if (scaler->p010) {
        [scaler->p010 upscale:input to:destination];
        return;
    }
    if (scaler->native) {
        if (scaler->paddedInput) {
            extendRightEdge(input, scaler->paddedInput);
            input = scaler->paddedInput;
        }
        VTLowLatencySuperResolutionScalerParameters *params = [[VTLowLatencySuperResolutionScalerParameters alloc]
            initWithSourceFrame:frame(input, timestamp) destinationFrame:frame(destination, timestamp)];
        process(scaler->native, params, "super-resolution");
        return;
    }
    id<MTLCommandBuffer> command = [scaler->queue commandBuffer];
    if (!command) {
        fail(3, "cannot allocate Metal command buffer");
    }
    CIImage *image = [CIImage imageWithCVPixelBuffer:input];
    [scaler->imageContext render:image toMTLTexture:scaler->rgbIn commandBuffer:command bounds:image.extent colorSpace:scaler->bt709];
    scaler->metal.colorTexture = scaler->rgbIn;
    scaler->metal.outputTexture = scaler->rgbOut;
    [scaler->metal encodeToCommandBuffer:command];
    id<MTLBlitCommandEncoder> blit = [command blitCommandEncoder];
    [blit copyFromTexture:scaler->rgbOut toTexture:scaler->rgbShared];
    [blit endEncoding];
    [command commit];
    [command waitUntilCompleted];
    if (command.status != MTLCommandBufferStatusCompleted) {
        fail(3, "MetalFX execution failed: %s", command.error.localizedDescription.UTF8String ?: "unknown error");
    }
    OSStatus status = VTPixelTransferSessionTransferImage(scaler->pixelTransfer, scaler->bgra, destination);
    if (status != noErr) {
        fail(3, "cannot convert MetalFX output to YUV (%d)", status);
    }
}

static CMTime timestamp(uint64_t index, Rate rate) {
    if (index > (uint64_t)INT64_MAX / rate.denominator) {
        fail(3, "media timestamp overflow");
    }
    return CMTimeMake((int64_t)(index * rate.denominator), rate.numerator);
}

typedef struct {
    CVPixelBufferRef source;
    CVPixelBufferRef generated[MaxPhases];
    __strong dispatch_group_t scaling;
} InputSlot;

static BOOL readInput(InputSlot *slot, uint8_t *packed, size_t frameBytes, size_t rowBytes) {
    CVPixelBufferRef buffer = slot->source;
    // On the 720p P010 path the decoded rows already match IOSurface strides.
    // Read directly into each native plane and avoid a full-frame staging copy.
    if (CVPixelBufferGetPixelFormatType(buffer) == P010 &&
        CVPixelBufferGetBytesPerRowOfPlane(buffer, 0) == rowBytes &&
        CVPixelBufferGetBytesPerRowOfPlane(buffer, 1) == rowBytes) {
        dispatch_group_wait(slot->scaling, DISPATCH_TIME_FOREVER);
        if (CVPixelBufferLockBaseAddress(buffer, 0)) fail(3, "cannot map P010 input");
        BOOL present = readFrame(CVPixelBufferGetBaseAddressOfPlane(buffer, 0), rowBytes * CVPixelBufferGetHeightOfPlane(buffer, 0));
        if (present && !readFrame(CVPixelBufferGetBaseAddressOfPlane(buffer, 1), rowBytes * CVPixelBufferGetHeightOfPlane(buffer, 1))) {
            fail(4, "truncated P010 input: missing chroma plane");
        }
        CVPixelBufferUnlockBaseAddress(buffer, 0);
        return present;
    }
    if (!readFrame(packed, frameBytes)) return NO;
    dispatch_group_wait(slot->scaling, DISPATCH_TIME_FOREVER);
    planeCopy(buffer, packed, rowBytes, YES);
    return YES;
}

// Interpolate on the caller, scale in presentation order, and write on a
// separate serial queue. Each surface stays owned until its last consumer
// finishes. The fixed rings keep a slow pipe from queuing more media in RAM.
static void submit(Upscaler *scaler, InputSlot *input, CVPixelBufferRef picture,
                   Options opts, uint64_t index, NSUInteger copies, uint64_t heldInputIndex) {
    if (scaler->passthrough && opts.mode == SDR8) {
        dispatch_group_async(input->scaling, scaler->writer, ^{ @autoreleasepool {
            for (NSUInteger i = 0; i < copies; ++i) {
                writeFrame(picture, scaler->writeScratch, opts.outWidth);
            }
        }});
        return;
    }
    dispatch_group_async(input->scaling, scaler->scaling, ^{ @autoreleasepool {
        size_t slot = scaler->nextOutput++ % OutputSlots;
        dispatch_group_t busy = scaler->outputBusy[slot];
        dispatch_group_wait(busy, DISPATCH_TIME_FOREVER);
        BOOL held = heldInputIndex != UINT64_MAX;
        CVPixelBufferRef output;
        if (held && scaler->heldOutput && scaler->heldInputIndex == heldInputIndex) {
            output = (__bridge CVPixelBufferRef)scaler->heldOutput;
        } else {
            scaler->heldOutput = nil;
            if (scaler->hevc) {
                output = [scaler->hevc newPixelBuffer];
                markColor(output, opts);
            } else if (held) {
                // Immutable across this run; the raw-output ring is reusable.
                output = pixels(opts.outWidth, opts.outHeight, P010, nil, opts);
            } else {
                output = scaler->outputs[slot];
            }
            upscale(scaler, picture, output, timestamp(index, opts.outRate));
            ++scaler->scaledFrames;
            if (held) {
                scaler->heldInputIndex = heldInputIndex;
                scaler->heldOutput = CFBridgingRelease(output);
            }
        }
        // The writer and VT may still read this picture after a new held run
        // begins. Keep an independent writer reference until all submissions.
        if (held) CVPixelBufferRetain(output);
        dispatch_group_async(busy, scaler->writer, ^{ @autoreleasepool {
            for (NSUInteger i = 0; i < copies; ++i) {
                if (scaler->hevc) [scaler->hevc encode:output index:index + i];
                else writeFrame(output, scaler->writeScratch, opts.outWidth * (opts.mode == SDR8 ? 1 : 2));
            }
            if (scaler->hevc || held) CVPixelBufferRelease(output);
        }});
    }});
}

static void interpolate(VTFrameProcessor *processor, HillsP010Processor *p010, CVPixelBufferRef prev, CVPixelBufferRef next, CVPixelBufferRef *generated,
                        CMTime prevTime, CMTime nextTime, Rate rate, uint64_t firstOutput, uint64_t offset,
                        uint64_t inputPeriod, uint64_t outputPeriod, NSUInteger count) {
    NSMutableArray<NSNumber *> *phases = [NSMutableArray arrayWithCapacity:count];
    NSMutableArray<VTFrameProcessorFrame *> *destinations = [NSMutableArray arrayWithCapacity:count];
    for (NSUInteger index = 0; index < count; ++index) {
        double phase = (double)(offset + index * outputPeriod) / (double)inputPeriod;
        [phases addObject:@(phase)];
        if (!p010) [destinations addObject:frame(generated[index], timestamp(firstOutput + index, rate))];
    }
    if (p010) {
        [p010 interpolatePrevious:prev next:next destinations:generated phases:phases];
        return;
    }
    VTLowLatencyFrameInterpolationParameters *params = [[VTLowLatencyFrameInterpolationParameters alloc]
        initWithSourceFrame:frame(next, nextTime)
              previousFrame:frame(prev, prevTime)
         interpolationPhase:phases
          destinationFrames:destinations];
    process(processor, params, "frame interpolation");
}

// Exercise the same two GPU stages used for playback. The upper half contains
// calibrated 10-bit luma/chroma steps. The lower half translates eight pixels.
static const uint16_t probeLevels[] = {64, 65, 80, 128, 256, 400, 401, 402, 403, 404, 510, 512, 600, 720, 800, 920, 939, 940};
enum { ProbeBands = sizeof(probeLevels) / sizeof(probeLevels[0]) };

static void probePattern(uint16_t *packed, Options opts, int shift) {
    for (int y = 0; y < opts.height; y++) {
        for (int x = 0; x < opts.width; x++) {
            int band = x * ProbeBands / opts.width;
            int u = MAX(0, x - shift);
            int level = probeLevels[band];
            if (y >= opts.height / 2) {
                level = 65 + ((u / 4 * 11 + y / 4 * 17 + ((u / 8) ^ (y / 16)) * 23) % 872);
            }
            *packed++ = level << 6;
        }
    }
    for (int y = 0; y < opts.height / 2; y++) {
        for (int x = 0; x < opts.width; x += 2) {
            int band = x * ProbeBands / opts.width;
            *packed++ = (500 + band) << 6;
            *packed++ = (524 - band) << 6;
        }
    }
}

static void probeLevelsMatch(CVPixelBufferRef output) {
    if (CVPixelBufferLockBaseAddress(output, kCVPixelBufferLock_ReadOnly)) fail(3, "cannot inspect P010 probe");
    size_t width = CVPixelBufferGetWidth(output);
    for (size_t plane = 0; plane < 2; plane++) {
        size_t height = CVPixelBufferGetHeightOfPlane(output, plane);
        size_t stride = CVPixelBufferGetBytesPerRowOfPlane(output, plane);
        const uint8_t *base = CVPixelBufferGetBaseAddressOfPlane(output, plane);
        const uint16_t *row = (const uint16_t *)(base + (height / 4) * stride);
        for (int i = 0; i < ProbeBands; i++) {
            size_t x = (2*i+1) * width / (2*ProbeBands);
            if (plane) x &= ~(size_t)1;
            if ((!plane && row[x] != probeLevels[i] * 64) ||
                (plane && (row[x] != (500+i)*64 || row[x+1] != (524-i)*64))) {
                fail(3, "10-bit probe mismatch on plane %zu, band %d", plane, i);
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(output, kCVPixelBufferLock_ReadOnly);
}

static void probeMotion(CVPixelBufferRef first, CVPixelBufferRef middle, Options opts) {
    if (CVPixelBufferLockBaseAddress(first, kCVPixelBufferLock_ReadOnly) ||
        CVPixelBufferLockBaseAddress(middle, kCVPixelBufferLock_ReadOnly)) fail(3, "cannot inspect P010 motion");
    double halfShift = 4.0 * opts.outWidth / opts.width;
    double warp = 0, hold = 0, blend = 0;
    for (int y = opts.outHeight * 5 / 8; y < opts.outHeight * 7 / 8; y += 7) {
        const uint16_t *a = (const uint16_t *)((const uint8_t *)CVPixelBufferGetBaseAddressOfPlane(first, 0) +
            y * CVPixelBufferGetBytesPerRowOfPlane(first, 0));
        const uint16_t *m = (const uint16_t *)((const uint8_t *)CVPixelBufferGetBaseAddressOfPlane(middle, 0) +
            y * CVPixelBufferGetBytesPerRowOfPlane(middle, 0));
        for (int x = 40; x < opts.outWidth - 40; x += 3) {
            double expected = a[(int)lrint(x - halfShift)];
            warp += fabs(m[x] - expected);
            hold += fabs(a[x] - expected);
            blend += fabs(0.5 * (a[x] + a[(int)lrint(x - 2 * halfShift)]) - expected);
        }
    }
    CVPixelBufferUnlockBaseAddress(middle, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferUnlockBaseAddress(first, kCVPixelBufferLock_ReadOnly);
    if (!hold || !blend || warp > fmin(hold, blend) * 0.8) {
        fail(3, "P010 midpoint motion check failed (relative errors %.3f / %.3f)", warp/hold, warp/blend);
    }
    fprintf(stderr, "jellyfin-metalfin-vt: P010 luma/chroma steps exact; midpoint MAE / held %.4f, / blended %.4f\n",
        warp / hold, warp / blend);
}

static void probeP010(Upscaler *scaler, InputSlot *inputs, uint8_t *scratch, Options opts) {
    probePattern((uint16_t *)scratch, opts, 0);
    planeCopy(inputs[0].source, scratch, opts.width * 2, YES);
    probePattern((uint16_t *)scratch, opts, 8);
    planeCopy(inputs[1].source, scratch, opts.width * 2, YES);
    if ([scaler->p010 comparePrevious:inputs[0].source next:inputs[1].source] != HillsP010Motion)
        fail(3, "translation classified as a held picture");
    [scaler->p010 interpolatePrevious:inputs[0].source next:inputs[1].source
                         destinations:inputs[0].generated phases:@[@0.5f]];
    [scaler->p010 upscale:inputs[0].source to:scaler->outputs[0]];
    [scaler->p010 upscale:inputs[0].generated[0] to:scaler->outputs[1]];
    probeLevelsMatch(scaler->outputs[0]);
    probeLevelsMatch(scaler->outputs[1]);
    probeMotion(scaler->outputs[0], scaler->outputs[1], opts);
}

int main(int argc, char **argv) {
    if (argc == 2 && !strcmp(argv[1], "--help")) {
        usage(stdout);
        return 0;
    }
    BOOL probe = argc > 1 && !strcmp(argv[1], "--probe");
    Options opts = options(argc - probe, argv + probe);
    @autoreleasepool {
        if (probe && (opts.bitrate || opts.mode == SDR8)) fail(2, "--probe uses raw P010 only");
        NSData *staticSEI = parseStaticSEI(opts.staticSEI);
        size_t sampleBytes = opts.mode == SDR8 ? 1 : 2;
        size_t inputBytes = (size_t)opts.width * opts.height * 3 / 2 * sampleBytes;
        unsigned char *packedIn = malloc(inputBytes);
        unsigned char *packedOut = opts.bitrate ? NULL : malloc((size_t)opts.outWidth * opts.outHeight * 3 / 2 * sampleBytes);
        if (!packedIn || (!opts.bitrate && !packedOut)) {
            fail(3, "cannot allocate raw transport buffers");
        }

        uint64_t inputPeriod = (uint64_t)opts.inRate.denominator * opts.outRate.numerator;
        uint64_t outputPeriod = (uint64_t)opts.outRate.denominator * opts.inRate.numerator;
        uint64_t divisor = gcd(inputPeriod, outputPeriod);
        inputPeriod /= divisor;
        outputPeriod /= divisor;
        BOOL exactDouble = inputPeriod == 2 * outputPeriod;

        BOOL passthrough = (opts.outWidth == opts.width && opts.outHeight == opts.height);
        BOOL useMetalNV12 = (opts.mode == SDR8 && passthrough && !exactDouble);

        OSType processorFormat = opts.mode == SDR8 ? NV12 : P010;
        VTLowLatencyFrameInterpolationConfiguration *interpolationConfig = nil;
        VTFrameProcessor *interpolator = nil;
        if (opts.mode == SDR8 && !useMetalNV12) {
            if (!VTLowLatencyFrameInterpolationConfiguration.isSupported) {
                fail(3, "VideoToolbox low-latency frame interpolation is unavailable");
            }
            interpolationConfig = [[VTLowLatencyFrameInterpolationConfiguration alloc]
                initWithFrameWidth:opts.width frameHeight:opts.height numberOfInterpolatedFrames:exactDouble ? 1 : 3];
            if (![interpolationConfig.frameSupportedPixelFormats containsObject:@(NV12)]) {
                fail(3, "VideoToolbox does not support limited-range NV12 interpolation at %dx%d", opts.width, opts.height);
            }
            interpolator = startProcessor(interpolationConfig, "VideoToolbox interpolation");
            if (!interpolator) fail(3, "cannot initialize frame interpolation");
        }

        InputSlot inputs[InputSlots] = {0};
        // Positive output phases per half-open interval. An exactly
        // divisible ratio always has an original frame at phase zero.
        NSUInteger bufferCount = (inputPeriod + outputPeriod - 1) / outputPeriod;
        if (inputPeriod % outputPeriod == 0) {
            --bufferCount;
        }
        for (NSUInteger i = 0; i < InputSlots; ++i) {
            inputs[i].source = pixels(opts.width, opts.height, processorFormat, interpolationConfig.sourcePixelBufferAttributes, opts);
            inputs[i].scaling = dispatch_group_create();
            for (NSUInteger j = 0; j < bufferCount; ++j) {
                inputs[i].generated[j] = pixels(opts.width, opts.height, processorFormat, interpolationConfig.destinationPixelBufferAttributes, opts);
            }
        }

        Upscaler scaler = {0};
        if (opts.bitrate) {
            scaler.hevc = [[HillsHEVCEncoder alloc] initWithWidth:opts.outWidth height:opts.outHeight
                frameDuration:CMTimeMake(opts.outRate.denominator, opts.outRate.numerator)
                bitrate:opts.bitrate keyInterval:opts.keyInterval primaries:primaries(opts.mode)
                transfer:transfer(opts.mode) matrix:matrix(opts.mode) staticSEI:staticSEI];
        }
        initializeUpscaler(&scaler, opts, useMetalNV12);
        scaler.scaling = dispatch_queue_create("hills.scale", DISPATCH_QUEUE_SERIAL);
        scaler.writer = dispatch_queue_create("hills.write", DISPATCH_QUEUE_SERIAL);
        scaler.writeScratch = packedOut;
        for (NSUInteger i = 0; i < OutputSlots; ++i) {
            scaler.outputBusy[i] = dispatch_group_create();
        }

        fprintf(stderr, "jellyfin-metalfin-vt: %dx%d %u/%u -> %dx%d %u/%u using %s\n",
            opts.width, opts.height, opts.inRate.numerator, opts.inRate.denominator,
            opts.outWidth, opts.outHeight, opts.outRate.numerator, opts.outRate.denominator,
            scaler.p010 ? (opts.mode == SDR8
                ? "VideoToolbox bidirectional motion estimation + Metal NV12 warp (native resolution)"
                : (scaler.passthrough
                    ? "VideoToolbox bidirectional motion estimation + Metal P010 warp (native resolution)"
                    : "VideoToolbox bidirectional motion estimation + Metal P010 warp and edge-adaptive cubic upscale")) :
            (scaler.passthrough ? "VideoToolbox interpolation (native resolution)" :
             (scaler.native ? "VideoToolbox interpolation + super-resolution" : "VideoToolbox interpolation + MetalFX Spatial")));

        if (probe) {
            probeP010(&scaler, inputs, packedIn, opts);
            return 0;
        }

        // Set up both processors while FFmpeg opens and seeks the source.
        if (!readInput(&inputs[0], packedIn, inputBytes, opts.width * sampleBytes)) {
            fail(4, "no input frames");
        }
        uint64_t numInput = 1;
        uint64_t numOutput = 0;
        uint64_t numGenerated = 0;
        uint64_t offset = 0;
        uint64_t heldInputIndex = UINT64_MAX;
        uint64_t limit = opts.maxOutputFrames ?: UINT64_MAX;
        while (true) @autoreleasepool {
            if (numOutput == limit) {
                if (!readFrame(packedIn, inputBytes)) break;
                ++numInput;
                continue;
            }
            InputSlot *prev = &inputs[(numInput - 1) % InputSlots];
            InputSlot *next = &inputs[numInput % InputSlots];
            if (!readInput(next, packedIn, inputBytes, opts.width * sampleBytes)) break;
            HillsP010FrameRelation relation = scaler.p010
                ? [scaler.p010 comparePrevious:prev->source next:next->source] : HillsP010Motion;
            if (relation != HillsP010Motion) {
                if (relation == HillsP010Duplicate && heldInputIndex == UINT64_MAX) heldInputIndex = numInput - 1;
                NSUInteger due = (inputPeriod - 1 - offset) / outputPeriod + 1;
                NSUInteger copies = MIN(due, limit - numOutput);
                submit(&scaler, prev, prev->source, opts, numOutput, copies, heldInputIndex);
                if (relation == HillsP010Cut) heldInputIndex = UINT64_MAX;
                numOutput += copies;
                offset = offset + due * outputPeriod - inputPeriod;
                ++numInput;
                continue;
            }
            if (offset == 0) {
                submit(&scaler, prev, prev->source, opts, numOutput++, 1, heldInputIndex);
                offset += outputPeriod;
            }

            heldInputIndex = UINT64_MAX;

            // For a partial final interval use the same phase set as a full
            // render. Skip scaling and transporting frames outside the window.
            NSUInteger count = offset < inputPeriod ? (inputPeriod - 1 - offset) / outputPeriod + 1 : 0;
            if (count > 0 && numOutput < limit) {
                interpolate(interpolator, scaler.p010, prev->source, next->source, prev->generated, timestamp(numInput - 1, opts.inRate),
                    timestamp(numInput, opts.inRate), opts.outRate, numOutput, offset, inputPeriod, outputPeriod, count);
                for (NSUInteger i = 0; i < count && numOutput < limit; ++i) {
                    submit(&scaler, prev, prev->generated[i], opts, numOutput++, 1, UINT64_MAX);
                }
                numGenerated += count;
            }
            offset += count * outputPeriod;
            offset -= inputPeriod;
            ++numInput;
        }

        if (offset < inputPeriod && numOutput < limit) {
            InputSlot *last = &inputs[(numInput - 1) % InputSlots];
            NSUInteger copies = MIN((inputPeriod - offset + outputPeriod - 1) / outputPeriod, limit - numOutput);
            submit(&scaler, last, last->source, opts, numOutput, copies, heldInputIndex);
            numOutput += copies;
        }

        dispatch_sync(scaler.scaling, ^{});
        dispatch_sync(scaler.writer, ^{});
        [scaler.hevc finish];
        fprintf(stderr, "jellyfin-metalfin-vt: %llu input, %llu output, %llu interpolated\n", numInput, numOutput, numGenerated);

        if (scaler.p010 && opts.mode != SDR8) fprintf(stderr, "jellyfin-metalfin-vt: %llu P010 pictures scaled\n", scaler.scaledFrames);

        [interpolator endSession];
        [scaler.native endSession];
        if (scaler.pixelTransfer) {
            VTPixelTransferSessionInvalidate(scaler.pixelTransfer);
            CFRelease(scaler.pixelTransfer);
            CFRelease(scaler.sharedTexture);
            CFRelease(scaler.textureCache);
            CGColorSpaceRelease(scaler.bt709);
            CVPixelBufferRelease(scaler.bgra);
        }
        if (scaler.paddedInput) {
            CVPixelBufferRelease(scaler.paddedInput);
        }
        for (NSUInteger i = 0; i < OutputSlots; ++i) {
            if (scaler.outputs[i]) CVPixelBufferRelease(scaler.outputs[i]);
        }
        for (NSUInteger i = 0; i < InputSlots; ++i) {
            for (NSUInteger j = 0; j < bufferCount; ++j) {
                CVPixelBufferRelease(inputs[i].generated[j]);
            }
            CVPixelBufferRelease(inputs[i].source);
        }
        free(packedIn);
        free(packedOut);
    }
    return 0;
}
