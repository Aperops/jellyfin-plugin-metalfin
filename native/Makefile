CC = xcrun --sdk macosx clang
CFLAGS ?= -O3 -Wall -Wextra
FRAMEWORKS = Foundation CoreFoundation CoreGraphics CoreImage CoreMedia CoreVideo Metal MetalFX VideoToolbox

.PHONY: all clean
all: jellyfin-metalfin-vt

jellyfin-metalfin-vt: jellyfin-metalfin-vt.m hills-p010.m hills-p010.h hills-p010.metal hills-hevc.m hills-hevc.h
	$(CC) $(CFLAGS) -fobjc-arc -mmacosx-version-min=26.0 $< hills-p010.m hills-hevc.m -Wl,-sectcreate,__TEXT,__hills_hdr,hills-p010.metal $(foreach framework,$(FRAMEWORKS),-framework $(framework)) -o $@

clean:
	rm -f jellyfin-metalfin-vt
