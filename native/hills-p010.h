#import <Foundation/Foundation.h>
#import <CoreVideo/CoreVideo.h>

typedef NS_ENUM(NSUInteger, HillsP010FrameRelation) {
    HillsP010Motion,
    HillsP010Cut,
    HillsP010Duplicate
};

@interface HillsP010Processor : NSObject
- (instancetype)initWithWidth:(int)width height:(int)height topLeft:(BOOL)topLeft nv12:(BOOL)nv12;
- (HillsP010FrameRelation)comparePrevious:(CVPixelBufferRef)previous next:(CVPixelBufferRef)next;
- (void)interpolatePrevious:(CVPixelBufferRef)previous next:(CVPixelBufferRef)next
               destinations:(CVPixelBufferRef *)destinations phases:(NSArray<NSNumber *> *)phases;
- (void)upscale:(CVPixelBufferRef)source to:(CVPixelBufferRef)destination;
@end
