"""Author a limited-range BT.709 chart, independently calculate its SDR and PQ references."""
import array
import math
import subprocess
from pathlib import Path

from markers import BIN, event

WIDTH, HEIGHT, FPS, DURATION = 1280, 720, 24, 16
# RGB' samples inside the BT.709 gamut. Neutral white stays separate from colour samples.
RGB = ((0,0,0),(.06,.06,.06),(.18,.18,.18),(.35,.35,.35),(.5,.5,.5),
       (.75,.75,.75),(.90,.90,.90),(1,1,1),(.80,.59,.48),(.45,.30,.23),
       (.80,.15,.13),(.12,.75,.20),(.16,.20,.80),(.10,.76,.77),(.74,.16,.74),(.82,.78,.14))
NAMES = ("black","shadow","dark_gray","gray","mid_gray","light_gray","highlight","white",
         "light_skin","dark_skin","red","green","blue","cyan","magenta","yellow")
GAMUT = ((.62740390,.32928304,.04331307),(.06909729,.91954040,.01136232),
         (.01639144,.08801331,.89559525))
M1,M2,C1,C2,C3 = 2610/16384,2523/32,3424/4096,2413/128,2392/128


def yuv(rgb, kr, kb, depth):
    r,g,b = rgb
    y = kr*r + (1-kr-kb)*g + kb*b
    s = 2**(depth-8)
    return tuple(round(v*s) for v in (16+219*y,128+112*(b-y)/(1-kb),128+112*(r-y)/(1-kr)))


def pq_encode(nits):
    x = (max(0,nits)/10000)**M1
    return ((C1+C2*x)/(1+C3*x))**M2


def pq_luminance(code):
    e = max(0,(code-64)/876)**(1/M2)
    return 10000*(max(0,e-C1)/(C2-C3*e))**(1/M1)


def reference(codes, depth, pq):
    s = 2**(depth-8)
    if not pq:
        return [round(v*4/s) for v in codes]
    y,cb,cr = (codes[0]/s-16)/219, (codes[1]/s-128)/224, (codes[2]/s-128)/224
    r,b = y+1.5748*cr, y+1.8556*cb
    g = (y-.2126*r-.0722*b)/.7152
    lin = [max(0,v)**2.4 for v in (r,g,b)]
    rgb = [pq_encode(203*sum(v*k for v,k in zip(lin,row))) for row in GAMUT]
    return list(yuv(rgb,.2627,.0593,10))


def generate_chart(path, depth):
    w,h = WIDTH,HEIGHT
    unit = 2**(depth-8)
    fmt = "B" if depth==8 else "H"
    def row(values):
        return array.array(fmt,values).tobytes()
    gray = row([32*unit]*w)
    chroma_neutral = row([128*unit]*(w//2))
    patches = [yuv(x,.2126,.0722,depth) for x in RGB]
    top = row([patches[x//80][0] for x in range(w)])*128
    ramp = row([round(16*unit+x/(w-1)*219*unit) for x in range(w)])*64
    # Closely spaced ten-bit values in the shadows expose an eight-bit intermediate.
    fine = row([round((96+min(7,x//160))/4)*unit if depth==8 else 96+min(7,x//160)
                for x in range(w)])*64
    chroma = b"".join(row([patches[x//40][p] for x in range(w//2)])*64 +
                      chroma_neutral*(h//2-64) for p in (1,2))
    left = row([32*unit]*w)
    size = len(left)//w
    phase_a = row([unit*(180 if x//8%2 else 225) for x in range(80)])
    phase_b = row([unit*(225 if x//8%2 else 180) for x in range(80)])
    codec = (["-c:v","libx264","-x264-params","colorprim=bt709:transfer=bt709:colormatrix=bt709",
              "-threads:v","2","-qp","8","-profile:v","high"] if depth==8 else
             ["-c:v","libx265","-x265-params","pools=2:frame-threads=2:lossless=1:bframes=0:"
              "colorprim=bt709:transfer=bt709:colormatrix=bt709:range=limited:log-level=error","-tag:v","hvc1"])
    start="0.18+mod(7*floor(t)+3*floor(t)*floor(t),17)*0.03"
    pulse=f"between(mod(t,1),{start},{start}+0.14)"
    cmd=[str(BIN/'ffmpeg'),'-nostdin','-v','error','-y','-f','rawvideo','-pixel_format',
         'yuv420p' if depth==8 else 'yuv420p10le','-video_size',f'{w}x{h}','-framerate',str(FPS),
         '-i','pipe:0','-f','lavfi','-i',f"aevalsrc='0.45*sin(2*PI*1000*t)*{pulse}':s=48000",
         '-t',str(DURATION),'-preset','ultrafast',*codec,'-color_range','tv','-colorspace','bt709',
         '-color_trc','bt709','-color_primaries','bt709','-c:a','aac',str(path)]
    with subprocess.Popen(cmd,stdin=subprocess.PIPE) as proc:
        for i in range(FPS*DURATION):
            t=i/FPS; bright=event(math.floor(t)) <= t < event(math.floor(t))+.14
            center = row([(235 if bright else 16)*unit]*w)*160
            x=96+(i*6)%(w-240)
            a=left[:x*size]+phase_a+left[(x+80)*size:]
            b=left[:x*size]+phase_b+left[(x+80)*size:]
            picture=top+ramp+fine+gray*24+center+gray*80+(a*8+b*8)*5+gray*120
            assert len(picture)==w*h*size
            proc.stdin.write(picture+chroma)
        proc.stdin.close()
        if proc.wait(): raise RuntimeError("chart encoding failed")
