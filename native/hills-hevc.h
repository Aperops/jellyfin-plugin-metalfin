#import <Foundation/Foundation.h>
#import <VideoToolbox/VideoToolbox.h>

@interface HillsHEVCEncoder : NSObject
- (instancetype)initWithWidth:(int)width height:(int)height frameDuration:(CMTime)duration
                      bitrate:(uint32_t)bitrate keyInterval:(uint32_t)keyInterval
                    primaries:(CFStringRef)primaries transfer:(CFStringRef)transfer
                       matrix:(CFStringRef)matrix staticSEI:(NSData *)staticSEI;
- (CVPixelBufferRef)newPixelBuffer CF_RETURNS_RETAINED;
- (void)encode:(CVPixelBufferRef)picture index:(uint64_t)index;
- (void)finish;
@end
