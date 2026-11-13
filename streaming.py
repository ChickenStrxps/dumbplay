"""Bounded, cumulative screen updates shared by WebSocket and WebRTC.

Patches contain every tile changed since the last *painted* receipt, including
tiles which changed and then reverted. They never depend on an unreceived frame.
The tiles are lossless encodings of the existing quality-88 JPEG's pixels.
"""
import io
import json
import math
import struct
import time
from dataclasses import dataclass
from functools import cached_property

TILE = 64
CHUNK = 12000
MAX_PACKET = 4 * 1024 * 1024
MAX_RATE = 6_000_000 / 8  # bytes/s, per player; audio has its own small budget


@dataclass(frozen=True)
class Tile:
    version: int
    box: tuple
    pixels: bytes
    @cached_property
    def data(self):
        from PIL import Image
        x, y, right, bottom = self.box
        image = Image.frombytes('RGB', (right - x, bottom - y), self.pixels)
        output = io.BytesIO()
        image.save(output, 'WEBP', lossless=True, method=0)
        return output.getvalue()


@dataclass(frozen=True)
class Picture:
    seq: int
    size: tuple
    jpeg: bytes
    tiles: tuple


class Encoder:
    def __init__(self):
        self.picture = None

    def encode(self, jpeg, seq):
        from PIL import Image
        image = Image.open(io.BytesIO(jpeg)).convert('RGB')
        previous = self.picture
        old = {tile.box: tile for tile in previous.tiles} if previous and previous.size == image.size else {}
        tiles = []
        for y in range(0, image.height, TILE):
            for x in range(0, image.width, TILE):
                box = (x, y, min(x + TILE, image.width), min(y + TILE, image.height))
                crop = image.crop(box)
                pixels = crop.tobytes()
                tile = old.get(box)
                if not tile or tile.pixels != pixels:
                    tile = Tile(seq, box, pixels)
                tiles.append(tile)
        self.picture = Picture(seq, image.size, jpeg, tuple(tiles))
        return self.picture


def packet(picture, base=0, size=None):
    """A full JPEG, or cumulative lossless patches when they actually save bytes."""
    changed = [t for t in picture.tiles if t.version > base]
    full = not base or size != picture.size or len(changed) > max(1, len(picture.tiles) // 4)
    pieces = []
    cost = 64 * len(changed)
    if not full:
        # Encode lazily: scrolling/full-motion screens use the original JPEG and
        # never pay to losslessly encode hundreds of regions that cannot help.
        for tile in changed:
            pieces.append(tile.data)
            cost += len(pieces[-1])
            if cost >= len(picture.jpeg) * .9:
                full = True
                break
    header = {'v': 2, 'seq': picture.seq, 'base': 0 if full else base,
              'w': picture.size[0], 'h': picture.size[1], 'full': full,
              'tiles': [] if full else [[*t.box, len(t.data)] for t in changed]}
    data = picture.jpeg if full else b''.join(pieces)
    meta = json.dumps(header, separators=(',', ':')).encode()
    result = struct.pack('>I', len(meta)) + meta + data
    if len(result) > MAX_PACKET:
        raise ValueError('Picture exceeds stream limit')
    return result


def chunks(seq, data):
    count = math.ceil(len(data) / CHUNK)
    for index in range(count):
        yield struct.pack('>4sIHH', b'DPC2', seq, index, count) + data[index * CHUNK:(index + 1) * CHUNK]


class Flow:
    """Pace bytes, cap outstanding work and back off when round trips grow.

    Paint receipts, rather than network arrival, control the budget. No old
    pictures are queued here: callers always select the latest captured picture.
    """
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.acked = 0
        self.size = None
        self.pending = {}
        self.rate = 2_000_000 / 8
        self.next = 0
        self.minimum = None
        self.rtt = .1
        self.adjusted = 0
        self.force = True
        self.sent = 0
        self.last_full = 0
        self.tiles = True

    def reset(self):
        self.acked = 0
        self.pending.clear()
        self.force = True
        self.next = 0

    def ready(self, picture, buffered=0):
        now = self.clock()
        # A lost update, failed decode or a lost ACK must never wedge a static screen.
        if self.pending and now - min(v[0] for v in self.pending.values()) > max(.8, self.rtt * 4):
            self.rate = max(32_000, self.rate * .65)
            self.reset()
        if buffered > 128_000 or now < self.next:
            return False
        budget = max(48_000, min(256_000, self.rate * (self.rtt + .05)))
        if len(self.pending) >= 8 or sum(v[1] for v in self.pending.values()) >= budget:
            return False
        return picture is not None and (self.force or picture.seq != self.sent)

    def prepare(self, picture):
        now = self.clock()
        full = self.force or not self.tiles or now - self.last_full > 5
        data = packet(picture, 0 if full else self.acked, self.size)
        # Record actual keyframes, not just requested ones.
        if not self.acked or full:
            self.last_full = now
        self.force = False
        self.size = picture.size
        self.sent = picture.seq
        self.pending[picture.seq] = (now, len(data))
        self.next = now + max(1 / 60, len(data) / self.rate)
        return data

    def receipt(self, seq):
        if not isinstance(seq, int) or isinstance(seq, bool) or seq not in self.pending:
            return False
        now = self.clock()
        elapsed = max(.001, now - self.pending[seq][0])
        self.minimum = elapsed if self.minimum is None else min(self.minimum, elapsed)
        self.rtt = self.rtt * .8 + elapsed * .2
        if now - self.adjusted > .5:
            if elapsed > self.minimum + max(.04, self.minimum * .5):
                self.rate = max(32_000, self.rate * .8)
            else:
                self.rate = min(MAX_RATE, self.rate * 1.08 + 4000)
            self.adjusted = now
        self.acked = max(self.acked, seq)
        self.pending = {n: value for n, value in self.pending.items() if n > seq}
        return True
