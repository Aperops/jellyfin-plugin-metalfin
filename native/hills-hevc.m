#import "hills-hevc.h"
#include <errno.h>
#include <stdio.h>
#include <unistd.h>

static void check(OSStatus status, const char *step) {
    if (status == noErr) return;
    fprintf(stderr, "jellyfin-metalfin-vt: %s (%d)\n", step, (int)status);
    exit(3);
}

static void writeBytes(const void *bytes, size_t length) {
    const uint8_t *data = bytes;
    while (length) {
        ssize_t n = write(STDOUT_FILENO, data, length);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) { perror("jellyfin-metalfin-vt: HEVC output"); exit(4); }
        data += n;
        length -= (size_t)n;
    }
}

static const uint8_t startCode[] = {0, 0, 0, 1};

static void writeAccessUnit(CMSampleBufferRef sample, BOOL forceIDR, NSData *sei) {
    CMFormatDescriptionRef format = CMSampleBufferGetFormatDescription(sample);
    int headerSize = 0;
    size_t sets = 0;
    check(CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(format, 0, NULL, NULL, &sets, &headerSize),
          "read HEVC format");
    if (headerSize != 4 || sets < 3) check(-1, "unexpected HEVC NAL framing");
    CMBlockBufferRef block = CMSampleBufferGetDataBuffer(sample);
    if (!block) check(-1, "missing compressed frame data");
    NSMutableData *data = [NSMutableData dataWithLength:CMBlockBufferGetDataLength(block)];
    uint8_t *bytes = data.mutableBytes;
    check(CMBlockBufferCopyDataBytes(block, 0, data.length, bytes), "read compressed frame");
    size_t afterDelimiter = 0, firstVCL = data.length;
    uint8_t pictureType = 0;
    for (size_t pos = 0; pos < data.length;) {
        if (data.length - pos < 6) check(-1, "truncated HEVC access unit");
        uint32_t bigEndian;
        memcpy(&bigEndian, bytes + pos, sizeof(bigEndian));
        size_t size = CFSwapInt32BigToHost(bigEndian);
        if (size < 2 || size > data.length - pos - 4) check(-1, "invalid HEVC NAL size");
        uint8_t type = (bytes[pos + 4] >> 1) & 63;
        if (pos == 0 && type == 35) afterDelimiter = size + 4;
        if (firstVCL == data.length && type <= 31) {
            firstVCL = pos;
            pictureType = type;
        }
        memcpy(bytes + pos, startCode, 4);
        pos += 4 + size;
    }
    if (firstVCL == data.length) check(-1, "missing HEVC picture");
    if (forceIDR && pictureType != 19 && pictureType != 20) check(-1, "segment boundary is not an HEVC IDR");
    if (pictureType < 16 || pictureType > 23) {
        writeBytes(bytes, data.length);
        return;
    }

    // Random-access segments must carry their own parameter sets. Apple's
    // sample may start with a prefix SEI, which belongs after VPS/SPS/PPS.
    writeBytes(bytes, afterDelimiter);
    for (size_t i = 0; i < sets; ++i) {
        const uint8_t *parameter = NULL;
        size_t length = 0;
        check(CMVideoFormatDescriptionGetHEVCParameterSetAtIndex(format, i, &parameter, &length, NULL, NULL),
              "read HEVC parameter set");
        writeBytes(startCode, 4);
        writeBytes(parameter, length);
    }
    writeBytes(bytes + afterDelimiter, firstVCL - afterDelimiter);
    if (sei.length) writeBytes(sei.bytes, sei.length);
    writeBytes(bytes + firstVCL, data.length - firstVCL);
}

@implementation HillsHEVCEncoder {
    VTCompressionSessionRef _session;
    CMTime _duration;
    uint32_t _keyInterval;
    NSData *_sei;
    uint64_t _emitted;
}

- (instancetype)initWithWidth:(int)width height:(int)height frameDuration:(CMTime)duration
                      bitrate:(uint32_t)bitrate keyInterval:(uint32_t)keyInterval
                    primaries:(CFStringRef)primaries transfer:(CFStringRef)transfer
                       matrix:(CFStringRef)matrix staticSEI:(NSData *)staticSEI {
    self = [super init];
    if (!self) return nil;
    _duration = duration;
    _keyInterval = keyInterval;
    _sei = [staticSEI copy];
    NSDictionary *spec = @{(id)kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder:@YES};
    NSDictionary *surface = @{(id)kCVPixelBufferPixelFormatTypeKey:@(kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange),
                              (id)kCVPixelBufferMetalCompatibilityKey:@YES,
                              (id)kCVPixelBufferIOSurfacePropertiesKey:@{}};
    check(VTCompressionSessionCreate(NULL, width, height, kCMVideoCodecType_HEVC, (__bridge CFDictionaryRef)spec,
          (__bridge CFDictionaryRef)surface, NULL, NULL, NULL, &_session), "create hardware HEVC encoder");
    NSDictionary *properties = @{
        (id)kVTCompressionPropertyKey_ProfileLevel:(id)kVTProfileLevel_HEVC_Main10_AutoLevel,
        (id)kVTCompressionPropertyKey_ColorPrimaries:(__bridge id)primaries,
        (id)kVTCompressionPropertyKey_TransferFunction:(__bridge id)transfer,
        (id)kVTCompressionPropertyKey_YCbCrMatrix:(__bridge id)matrix,
        (id)kVTCompressionPropertyKey_RealTime:@YES,
        (id)kVTCompressionPropertyKey_AllowFrameReordering:@NO,
        (id)kVTCompressionPropertyKey_AllowOpenGOP:@NO,
        (id)kVTCompressionPropertyKey_MaxKeyFrameInterval:@(keyInterval),
        (id)kVTCompressionPropertyKey_AverageBitRate:@(bitrate),
        (id)kVTCompressionPropertyKey_DataRateLimits:@[@(bitrate / 8), @1],
        (id)kVTCompressionPropertyKey_HDRMetadataInsertionMode:(id)kVTHDRMetadataInsertionMode_None
    };
    for (NSString *key in properties) {
        check(VTSessionSetProperty(_session, (__bridge CFStringRef)key, (__bridge CFTypeRef)properties[key]),
              key.UTF8String);
    }
    check(VTCompressionSessionPrepareToEncodeFrames(_session), "prepare hardware HEVC encoder");
    CFTypeRef hardware = NULL;
    check(VTSessionCopyProperty(_session, kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder, NULL, &hardware),
          "inspect HEVC hardware session");
    if (!hardware || !CFEqual(hardware, kCFBooleanTrue)) check(-1, "HEVC hardware encoder unavailable");
    CFRelease(hardware);
    return self;
}

- (CVPixelBufferRef)newPixelBuffer {
    // VT retains submitted IOSurfaces until the codec no longer needs them.
    // Its pool recycles them only after that point, including reference frames.
    CVPixelBufferPoolRef pool = VTCompressionSessionGetPixelBufferPool(_session);
    if (!pool) check(-1, "missing HEVC encoder surface pool");
    CVPixelBufferRef buffer = NULL;
    NSDictionary *limit = @{(id)kCVPixelBufferPoolAllocationThresholdKey:@16};
    check(CVPixelBufferPoolCreatePixelBufferWithAuxAttributes(NULL, pool, (__bridge CFDictionaryRef)limit, &buffer),
          "allocate HEVC encoder surface");
    if (CVPixelBufferGetPixelFormatType(buffer) != kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange ||
        !CVPixelBufferGetIOSurface(buffer)) check(-1, "hardware encoder did not provide a P010 IOSurface");
    return buffer;
}

- (void)encode:(CVPixelBufferRef)picture index:(uint64_t)index {
    BOOL force = index % _keyInterval == 0;
    CMTime pts = CMTimeMake((int64_t)index * _duration.value, _duration.timescale);
    NSDictionary *properties = force ? @{(id)kVTEncodeFrameOptionKey_ForceKeyFrame:@YES} : nil;
    // Like FFmpeg's VT encoder, supply the exact CFR PTS and let the encoder
    // infer duration. The M4 rate controller then preserves finer gradations
    // at the same bitrate and data-rate limit in short independently coded GOPs.
    check(VTCompressionSessionEncodeFrameWithOutputHandler(_session, picture, pts, kCMTimeInvalid,
          (__bridge CFDictionaryRef)properties, NULL, ^(OSStatus status, VTEncodeInfoFlags flags, CMSampleBufferRef sample) {
        @autoreleasepool {
            check(status, "hardware HEVC compression");
            if (!sample || (flags & kVTEncodeInfo_FrameDropped)) check(-1, "hardware HEVC encoder dropped a frame");
            if (self->_emitted++ != index || CMTimeCompare(pts, CMSampleBufferGetPresentationTimeStamp(sample)) != 0)
                check(-1, "out-of-order HEVC picture");
            writeAccessUnit(sample, force, self->_sei);
        }
    }), "submit HEVC frame");
    // Hardware implementations may omit MaxFrameDelayCount. Periodic drains
    // place a deterministic bound on unreturned pool surfaces for all codecs.
    if (index % 8 == 7) check(VTCompressionSessionCompleteFrames(_session, pts), "flush HEVC frame batch");
}

- (void)finish {
    check(VTCompressionSessionCompleteFrames(_session, kCMTimeInvalid), "drain hardware HEVC encoder");
    VTCompressionSessionInvalidate(_session);
    CFRelease(_session);
    _session = NULL;
}
@end
