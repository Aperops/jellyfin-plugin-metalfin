#import "hills-p010.h"
#import <Metal/Metal.h>
#import <VideoToolbox/VideoToolbox.h>
#import <VideoToolbox/VTMotionEstimationSession.h>
#import <VideoToolbox/VTMotionEstimationSessionProperties.h>
#import <mach-o/getsect.h>
#import <mach-o/ldsyms.h>

static void stop(NSString *message) __attribute__((noreturn));
static void stop(NSString *message) {
    fprintf(stderr, "jellyfin-metalfin-vt: %s\n", message.UTF8String);
    exit(3);
}

@implementation HillsP010Processor {
    VTMotionEstimationSessionRef _motion;
    uint32_t _topLeft;
    BOOL _nv12;
    CVMetalTextureCacheRef _cache;
    id<MTLCommandQueue> _queue;
    id<MTLComputePipelineState> _warp, _upscale;
}

- (instancetype)initWithWidth:(int)width height:(int)height topLeft:(BOOL)topLeft nv12:(BOOL)nv12 {
    self = [super init];
    if (!self) return nil;
    _topLeft = topLeft;
    _nv12 = nv12;
    NSDictionary *options = @{
        (id)kVTMotionEstimationSessionCreationOption_MotionVectorSize: @16,
        (id)kVTMotionEstimationSessionCreationOption_UseMultiPassSearch: @YES
    };
    OSStatus status = VTMotionEstimationSessionCreate(NULL, (__bridge CFDictionaryRef)options, width, height, &_motion);
    if (status) stop([NSString stringWithFormat:@"cannot start motion estimation (%d)", status]);
    CFDictionaryRef attributes = NULL;
    status = VTMotionEstimationSessionCopySourcePixelBufferAttributes(_motion, &attributes);
    NSDictionary *attrs = CFBridgingRelease(attributes);
    NSArray *formats = attrs[(id)kCVPixelBufferPixelFormatTypeKey];
    OSType expectedFormat = nv12 ? kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
                                 : kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange;
    if (status || ![formats containsObject:@(expectedFormat)]) {
        stop(nv12 ? @"hardware motion estimator does not accept native NV12"
                  : @"hardware motion estimator does not accept native P010");
    }
    id<MTLDevice> device = MTLCreateSystemDefaultDevice();
    _queue = [device newCommandQueue];
    if (!_queue || CVMetalTextureCacheCreate(NULL, NULL, device, NULL, &_cache)) stop(@"cannot start P010 Metal processing");
    unsigned long length = 0;
    const uint8_t *source = getsectiondata(&_mh_execute_header, "__TEXT", "__hills_hdr", &length);
    NSString *shader = source ? [[NSString alloc] initWithBytes:source length:length encoding:NSUTF8StringEncoding] : nil;
    NSError *error = nil;
    id<MTLLibrary> library = shader ? [device newLibraryWithSource:shader options:nil error:&error] : nil;
    if (!library) stop(error.localizedDescription ?: @"missing embedded P010 shaders");
    _warp = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"warpPlane"] error:&error];
    _upscale = [device newComputePipelineStateWithFunction:[library newFunctionWithName:@"upscalePlane"] error:&error];
    if (!_warp || !_upscale) stop(error.localizedDescription ?: @"cannot initialize P010 shaders");
    return self;
}

- (void)dealloc {
    if (_cache) CFRelease(_cache);
    if (_motion) {
        VTMotionEstimationSessionInvalidate(_motion);
        CFRelease(_motion);
    }
}

// For the current frame, each vector locates matching pixels in reference.
- (void)vectorsFrom:(CVPixelBufferRef)current to:(CVPixelBufferRef)reference
               flags:(VTMotionEstimationFrameFlags)flags group:(dispatch_group_t)group
          completion:(void (^)(CVPixelBufferRef))complete {
    size_t minWidth = (CVPixelBufferGetWidth(current) + 15) / 16;
    size_t minHeight = (CVPixelBufferGetHeight(current) + 15) / 16;
    dispatch_group_enter(group);
    OSStatus status = VTMotionEstimationSessionEstimateMotionVectors(_motion, reference, current, flags, NULL,
        ^(OSStatus result, VTMotionEstimationInfoFlags infoFlags, CFDictionaryRef info, CVPixelBufferRef vectors) {
            (void)infoFlags; (void)info;
            if (result || !vectors || CVPixelBufferGetPixelFormatType(vectors) != kCVPixelFormatType_TwoComponent16Half ||
                CVPixelBufferGetWidth(vectors) < minWidth || CVPixelBufferGetHeight(vectors) < minHeight) {
                stop([NSString stringWithFormat:@"invalid hardware motion vectors (%d)", result]);
            }
            complete(vectors);
            dispatch_group_leave(group);
        });
    if (status) stop([NSString stringWithFormat:@"cannot submit motion estimation (%d)", status]);
}

- (id<MTLTexture>)texture:(CVPixelBufferRef)pixels plane:(NSUInteger)plane keep:(NSMutableArray *)retained {
    BOOL planar = CVPixelBufferIsPlanar(pixels);
    MTLPixelFormat format = !planar ? MTLPixelFormatRG16Float
        : (_nv12 ? (plane ? MTLPixelFormatRG8Unorm : MTLPixelFormatR8Unorm)
                 : (plane ? MTLPixelFormatRG16Unorm : MTLPixelFormatR16Unorm));
    size_t width = planar ? CVPixelBufferGetWidthOfPlane(pixels, plane) : CVPixelBufferGetWidth(pixels);
    size_t height = planar ? CVPixelBufferGetHeightOfPlane(pixels, plane) : CVPixelBufferGetHeight(pixels);
    CVMetalTextureRef wrapped = NULL;
    CVReturn status = CVMetalTextureCacheCreateTextureFromImage(NULL, _cache, pixels, NULL, format, width, height, plane, &wrapped);
    if (status || !wrapped) stop([NSString stringWithFormat:@"cannot map Metal plane (%d)", status]);
    id<MTLTexture> texture = CVMetalTextureGetTexture(wrapped);
    [retained addObject:CFBridgingRelease(wrapped)];
    return texture;
}

static void dispatchPlane(id<MTLComputeCommandEncoder> encoder, id<MTLComputePipelineState> pipeline, id<MTLTexture> output) {
    [encoder setComputePipelineState:pipeline];
    [encoder dispatchThreads:MTLSizeMake(output.width, output.height, 1) threadsPerThreadgroup:MTLSizeMake(16, 8, 1)];
}

static void finish(id<MTLCommandBuffer> command) {
    if (!command) stop(@"cannot create P010 command buffer");
    [command commit];
    [command waitUntilCompleted];
    if (command.status != MTLCommandBufferStatusCompleted) stop(command.error.localizedDescription ?: @"P010 Metal processing failed");
}

// Large changes in both the sampled picture and its distribution indicate
// an abrupt cut. Histogram comparison tolerates ordinary pans and object motion.
- (HillsP010FrameRelation)comparePrevious:(CVPixelBufferRef)first next:(CVPixelBufferRef)next {
    if (CVPixelBufferLockBaseAddress(first, kCVPixelBufferLock_ReadOnly) ||
        CVPixelBufferLockBaseAddress(next, kCVPixelBufferLock_ReadOnly)) stop(@"cannot inspect P010 scene change");
    int histogram[3][32] = {0};
    uint64_t difference = 0;
    int width = (int)CVPixelBufferGetWidth(first), height = (int)CVPixelBufferGetHeight(first);
    const uint8_t *planes[2][2];
    size_t strides[2][2];
    CVPixelBufferRef frames[] = {first, next};
    for (int i = 0; i < 2; i++) {
        for (int p = 0; p < 2; p++) {
            planes[i][p] = CVPixelBufferGetBaseAddressOfPlane(frames[i], p);
            strides[i][p] = CVPixelBufferGetBytesPerRowOfPlane(frames[i], p);
        }
    }
    int samples = 0;
    for (int row = 0; row < 24; ++row) {
        int y = (2*row + 1)*height/48;
        for (int col = 0; col < 32; ++col) {
            int x = (2*col + 1)*width/64;
            for (int c = 0; c < 3; ++c) {
                int plane = c != 0, index = plane ? (x & ~1) + c - 1 : x;
                const uint8_t *rowA = planes[0][plane] + (y >> plane) * strides[0][plane];
                const uint8_t *rowB = planes[1][plane] + (y >> plane) * strides[1][plane];
                if (_nv12) {
                    histogram[c][rowA[index] >> 3]++;
                    histogram[c][rowB[index] >> 3]--;
                    difference += (uint64_t)(abs((int)rowA[index] - (int)rowB[index]) * 4);
                } else {
                    const uint16_t *a = (const uint16_t *)rowA;
                    const uint16_t *b = (const uint16_t *)rowB;
                    histogram[c][a[index] >> 11]++;
                    histogram[c][b[index] >> 11]--;
                    difference += abs((int)(a[index] >> 6) - (int)(b[index] >> 6));
                }
            }
            samples++;
        }
    }
    // The sparse samples only reject candidates. A held picture requires
    // byte-for-byte equality over every visible luma and chroma sample.
    BOOL identical = difference == 0;
    size_t rowBytes = (size_t)width * (_nv12 ? sizeof(uint8_t) : sizeof(uint16_t));
    for (int p = 0; identical && p < 2; ++p) {
        size_t rows = CVPixelBufferGetHeightOfPlane(first, p);
        if (strides[0][p] == rowBytes && strides[1][p] == rowBytes) {
            identical = memcmp(planes[0][p], planes[1][p], rows * rowBytes) == 0;
        } else {
            for (size_t y = 0; identical && y < rows; ++y) {
                identical = memcmp(planes[0][p] + y * strides[0][p], planes[1][p] + y * strides[1][p], rowBytes) == 0;
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(next, kCVPixelBufferLock_ReadOnly);
    CVPixelBufferUnlockBaseAddress(first, kCVPixelBufferLock_ReadOnly);
    if (identical) return HillsP010Duplicate;
    int maxDistance = 0;
    for (int c = 0; c < 3; ++c) {
        int distance = 0;
        for (int k = 0; k < 32; ++k) distance += abs(histogram[c][k]);
        maxDistance = MAX(maxDistance, distance);
    }
    return maxDistance > samples * 1.3 && difference > (uint64_t)samples * 190 ? HillsP010Cut : HillsP010Motion;
}

- (void)interpolatePrevious:(CVPixelBufferRef)previous next:(CVPixelBufferRef)next
               destinations:(CVPixelBufferRef *)destinations phases:(NSArray<NSNumber *> *)phases {
    __block CVPixelBufferRef forward = NULL, backward = NULL;
    dispatch_group_t ready = dispatch_group_create();
    [self vectorsFrom:previous to:next flags:kVTMotionEstimationFrameFlags_CurrentBufferWillBeNextReferenceBuffer
                group:ready completion:^(CVPixelBufferRef vectors) { forward = CVPixelBufferRetain(vectors); }];
    [self vectorsFrom:next to:previous flags:0 group:ready
           completion:^(CVPixelBufferRef vectors) { backward = CVPixelBufferRetain(vectors); }];
    dispatch_group_wait(ready, DISPATCH_TIME_FOREVER);
    __attribute__((objc_precise_lifetime)) NSMutableArray *retained = [NSMutableArray array];
    id<MTLCommandBuffer> command = [_queue commandBuffer];
    id<MTLComputeCommandEncoder> encoder = [command computeCommandEncoder];
    [encoder setBytes:&_topLeft length:sizeof(_topLeft) atIndex:2];
    uint32_t is8Bit = _nv12 ? 1 : 0;
    [encoder setBytes:&is8Bit length:sizeof(is8Bit) atIndex:3];
    [encoder setTexture:[self texture:forward plane:0 keep:retained] atIndex:2];
    [encoder setTexture:[self texture:backward plane:0 keep:retained] atIndex:3];
    for (uint32_t plane = 0; plane < 2; ++plane) {
        [encoder setTexture:[self texture:previous plane:plane keep:retained] atIndex:0];
        [encoder setTexture:[self texture:next plane:plane keep:retained] atIndex:1];
        [encoder setBytes:&plane length:sizeof(plane) atIndex:1];
        for (NSUInteger i = 0; i < phases.count; ++i) {
            id<MTLTexture> output = [self texture:destinations[i] plane:plane keep:retained];
            float phase = phases[i].floatValue;
            [encoder setTexture:output atIndex:4];
            [encoder setBytes:&phase length:sizeof(phase) atIndex:0];
            dispatchPlane(encoder, _warp, output);
        }
    }
    [encoder endEncoding];
    finish(command);
    CVPixelBufferRelease(forward);
    CVPixelBufferRelease(backward);
}

- (void)upscale:(CVPixelBufferRef)source to:(CVPixelBufferRef)destination {
    __attribute__((objc_precise_lifetime)) NSMutableArray *retained = [NSMutableArray array];
    id<MTLCommandBuffer> command = [_queue commandBuffer];
    if (CVPixelBufferGetWidth(source) == CVPixelBufferGetWidth(destination) &&
        CVPixelBufferGetHeight(source) == CVPixelBufferGetHeight(destination)) {
        id<MTLBlitCommandEncoder> blit = [command blitCommandEncoder];
        for (uint32_t plane = 0; plane < 2; ++plane) {
            [blit copyFromTexture:[self texture:source plane:plane keep:retained]
                        toTexture:[self texture:destination plane:plane keep:retained]];
        }
        [blit endEncoding];
        finish(command);
        return;
    }
    id<MTLComputeCommandEncoder> encoder = [command computeCommandEncoder];
    [encoder setBytes:&_topLeft length:sizeof(_topLeft) atIndex:1];
    for (uint32_t plane = 0; plane < 2; ++plane) {
        id<MTLTexture> output = [self texture:destination plane:plane keep:retained];
        [encoder setTexture:[self texture:source plane:plane keep:retained] atIndex:0];
        [encoder setTexture:output atIndex:1];
        [encoder setBytes:&plane length:sizeof(plane) atIndex:0];
        dispatchPlane(encoder, _upscale, output);
    }
    [encoder endEncoding];
    finish(command);
}
@end
