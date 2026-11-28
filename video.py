"""Low-delay H.264 for the browser relay and the WebRTC video track."""
from fractions import Fraction
import struct
import time

FPS = 60
WIDTH, HEIGHT = 848, 480  # Fits H.264 level 3.1 at 60 fps.
BITRATE = 1_500_000
TIME_BASE = Fraction(1, 90_000)


class H264:
    def __init__(self, bitrate=BITRATE, size=(WIDTH, HEIGHT), constrained=False):
        self.bitrate = bitrate
        self.width, self.height = size
        self.constrained = constrained
        self.codec = None
        self.started = None
        self.last_pts = -1

    def open(self):
        import av

        options = {
            'h264_nvenc': {'preset': 'p1', 'tune': 'ull', 'zerolatency': '1',
                           'delay': '0', 'rc': 'cbr', 'forced-idr': '1'},
            'libx264': {'preset': 'ultrafast', 'tune': 'zerolatency',
                        'x264-params': 'repeat-headers=1:scenecut=0'},
        }
        if self.constrained:
            kbps = self.bitrate // 1000
            options['libx264']['x264-params'] += f':vbv-maxrate={kbps}:vbv-bufsize={kbps // 4}'
        for name, settings in options.items():
            try:
                codec = av.CodecContext.create(name, 'w')
                codec.width, codec.height = self.width, self.height
                codec.pix_fmt = 'yuv420p'
                codec.time_base, codec.framerate = TIME_BASE, Fraction(FPS)
                codec.bit_rate = self.bitrate
                codec.gop_size = FPS // 2
                codec.max_b_frames = 0
                codec.options = dict(settings, profile='baseline', level='3.1')
                codec.open()
                self.codec = codec
                return name
            except av.FFmpegError:
                if name == 'libx264':
                    raise

    def encode(self, image, captured, keyframe=False):
        import av

        if self.codec is None:
            self.open()
        if self.started is None:
            self.started = captured
        # Letterbox instead of stretching 4:3 and ultrawide games.
        width, height = self.width, self.height
        if abs(image.width * height - image.height * width) > max(width, height) * 2:
            from PIL import Image, ImageOps
            fitted = ImageOps.contain(image, (width, height), Image.Resampling.BILINEAR)
            image = Image.new('RGB', (width, height))
            image.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
        frame = av.VideoFrame.from_image(image).reformat(width=width, height=height, format='yuv420p')
        frame.pts = self.last_pts = max(self.last_pts + 1, round((captured - self.started) / TIME_BASE))
        frame.time_base = TIME_BASE
        if keyframe:
            frame.pict_type = av.video.frame.PictureType.I
        return self.codec.encode(frame)


class RelayVideo:
    """Encode the latest capture only when there is room on the wire."""
    def __init__(self, clock=time.monotonic, *, constrained=False):
        self.clock = clock
        self.pending = {}
        self.rate = 750_000 if constrained else BITRATE
        self.min_rate = 200_000 if constrained else 400_000
        self.max_rate = 1_300_000 if constrained else 2_500_000
        self.rtt = .08
        self.minimum = None
        self.adjusted = -1.0
        self.next = 0
        self.sent = 0
        self.encoder = H264(self.rate, (640, 360) if constrained else (WIDTH, HEIGHT), constrained)
        self.force = True

    def reset(self):
        self.pending.clear()
        self.force = True

    def ready(self, frame):
        now = self.clock()
        if self.pending and now - next(iter(self.pending.values()))[0] > max(.65, self.rtt * 4):
            self.rate = max(self.min_rate, int(self.rate * .65))
            self.reset()
        budget = max(18_000, min(100_000, self.rate / 8 * (self.rtt + .065)))
        return (frame is not None and (frame[0] != self.sent or self.force) and now >= self.next
                and len(self.pending) < 14 and sum(size for _, size in self.pending.values()) < budget)

    def encode(self, frame):
        seq, captured, image = frame
        # Reopening on a material rate change keeps the packet chain decodable
        # and avoids reinitializing hardware in response to individual receipts.
        if not .75 <= self.rate / self.encoder.bitrate <= 1.3:
            self.encoder.bitrate = self.rate
            self.encoder.open()
            self.force = True
        return [(seq, packet) for packet in self.encoder.encode(image, captured, self.force)]

    def sent_packet(self, seq, packet):
        data = struct.pack('>IB', seq, int(packet.is_keyframe)) + bytes(packet)
        now = self.clock()
        self.pending[seq] = (now, len(data))
        self.sent, self.force = seq, False
        # Permit small bursts and absorb an occasional large keyframe.
        self.next = max(now - .06, self.next) + 8 * len(data) / self.rate
        return data

    def receipt(self, seq):
        if type(seq) is not int or seq not in self.pending:
            return
        now = self.clock()
        elapsed = now - self.pending[seq][0]
        self.minimum = elapsed if self.minimum is None else min(self.minimum, elapsed)
        self.rtt = .85 * self.rtt + .15 * elapsed
        if now - self.adjusted > .5:
            if elapsed > self.minimum + max(.045, self.minimum * .65):
                self.rate = max(self.min_rate, int(self.rate * .8))
            else:
                self.rate = min(self.max_rate, int(self.rate * 1.07))
            self.adjusted = now
        self.pending = {n: value for n, value in self.pending.items() if n > seq}
