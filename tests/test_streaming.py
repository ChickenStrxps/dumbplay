import io
import json
import random
import struct
import unittest

from PIL import Image, ImageDraw
from streaming import Encoder, Flow, chunks, packet


def unpack(data):
    size = struct.unpack('>I', data[:4])[0]
    return json.loads(data[4:4 + size]), data[4 + size:]


def jpeg(image):
    data = io.BytesIO()
    image.save(data, 'JPEG', quality=88)
    return data.getvalue()


def apply(canvas, data):
    meta, payload = unpack(data)
    if meta['full']:
        return Image.open(io.BytesIO(payload)).convert('RGB'), meta['seq']
    offset = 0
    for x, y, right, bottom, length in meta['tiles']:
        canvas.paste(Image.open(io.BytesIO(payload[offset:offset + length])), (x, y))
        offset += length
    return canvas, meta['seq']


class StreamTest(unittest.TestCase):
    def setUp(self):
        self.image = Image.frombytes('RGB', (512, 320), random.Random(52).randbytes(512 * 320 * 3))
        self.encoder = Encoder()
        self.first = self.encoder.encode(jpeg(self.image), 1)

    def change(self, seq, box, color):
        ImageDraw.Draw(self.image).rectangle(box, fill=color)
        return self.encoder.encode(jpeg(self.image), seq)

    def test_patches_match_full_jpeg_exactly_even_when_updates_are_skipped_and_revert(self):
        initial = self.image.copy()
        second = self.change(2, (0, 0, 31, 31), 'red')
        self.image.paste(initial.crop((0, 0, 64, 64)), (0, 0))
        third = self.change(3, (128, 128, 159, 159), 'green')
        baseline, _ = apply(None, packet(self.first))
        # Receiver may have painted frame 2 but its receipt hasn't reached the sender.
        baseline, _ = apply(baseline, packet(second, 1, self.first.size))
        update = packet(third, 1, self.first.size)
        self.assertFalse(unpack(update)[0]['full'])
        actual, _ = apply(baseline, update)
        expected = Image.open(io.BytesIO(third.jpeg)).convert('RGB')
        self.assertEqual(actual.tobytes(), expected.tobytes())
        # It also works when frame 2 was lost entirely.
        baseline, _ = apply(None, packet(self.first))
        actual, _ = apply(baseline, update)
        self.assertEqual(actual.tobytes(), expected.tobytes())

    def test_full_frame_when_patches_cost_more_or_dimensions_change(self):
        other = Image.frombytes('RGB', (512, 320), random.Random(1).randbytes(512 * 320 * 3))
        changed = self.encoder.encode(jpeg(other), 2)
        self.assertTrue(unpack(packet(changed, 1, self.first.size))[0]['full'])
        smaller = self.encoder.encode(jpeg(other.resize((320, 240))), 3)
        self.assertTrue(unpack(packet(smaller, 2, changed.size))[0]['full'])

    def test_random_loss_delayed_receipts_and_reordering_do_not_leave_stale_tiles(self):
        rng = random.Random(13)
        canvas, applied = apply(None, packet(self.first))
        acknowledged = 1
        pending = []
        for seq in range(2, 82):
            tile = rng.randrange(24)
            x, y = (tile % 8) * 64, (tile // 8) * 64
            picture = self.change(seq, (x, y, x + 31, y + 31), rng.choice(['red', 'green', 'black', 'white']))
            data = packet(picture, acknowledged, self.first.size)
            expected = Image.open(io.BytesIO(picture.jpeg)).convert('RGB').tobytes()
            if rng.random() > .25:
                pending.append((seq, data, expected))
            rng.shuffle(pending)
            if pending:
                newest, data, expected = pending.pop()
                if newest > applied:
                    canvas, applied = apply(canvas, data)
                    self.assertEqual(canvas.tobytes(), expected)
                    if rng.random() > .4:
                        acknowledged = applied

    def test_quantized_unchanged_picture_can_be_acknowledged_without_pixel_data(self):
        same = self.encoder.encode(self.first.jpeg, 2)
        data = packet(same, 1, same.size)
        meta, payload = unpack(data)
        self.assertEqual((meta['full'], meta['tiles'], payload), (False, [], b''))

    def test_missing_receipts_recover_even_when_the_game_stops_changing(self):
        clock = [10.0]
        flow = Flow(lambda: clock[0])
        data = flow.prepare(self.first)
        clock[0] += 2
        self.assertTrue(flow.ready(self.first))
        self.assertTrue(unpack(flow.prepare(self.first))[0]['full'])
        self.assertTrue(flow.receipt(1))
        self.assertFalse(flow.ready(self.first))
        self.assertFalse(flow.receipt(999999))

    def test_slow_link_has_bounded_outstanding_data_and_reduces_rate(self):
        clock = [10.0]
        flow = Flow(lambda: clock[0])
        flow.prepare(self.first)
        clock[0] += .05; flow.receipt(1)
        baseline = flow.rate
        changed = self.change(2, (0, 0, 31, 31), 'red')
        clock[0] += 1; flow.prepare(changed)
        clock[0] += .3; flow.receipt(2)
        self.assertLess(flow.rate, baseline)
        self.assertFalse(flow.ready(changed, buffered=200000))
        flow.tiles = False; flow.reset()
        self.assertTrue(unpack(flow.prepare(changed))[0]['full'])

    def test_chunks_are_small_and_reassemble_without_order_assumptions(self):
        data = packet(self.first)
        pieces = list(chunks(1, data))
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(p) <= 12012 for p in pieces))
        random.Random(4).shuffle(pieces)
        joined = b''.join(p[12:] for p in sorted(pieces, key=lambda p: struct.unpack('>4sIHH', p[:12])[2]))
        self.assertEqual(joined, data)


class AudioTest(unittest.TestCase):
    def test_opus_encodes_normalized_quiet_host_sound(self):
        import av
        import numpy as np
        from realtime import OpusEncoder
        encoder = OpusEncoder()
        samples = np.sin(np.arange(4410) * 2 * np.pi * 440 / 44100).astype('float32') * .00004
        pcm = np.repeat(samples, 2).astype('<f4').tobytes()
        packets = list(encoder.encode(pcm, 'f32', 10000))
        self.assertGreater(len(packets), 2)
        self.assertLess(sum(len(data) for _, data in packets), len(pcm) // 5)
        decoder = av.CodecContext.create('opus', 'r')
        decoded = [frame.to_ndarray() for _, data in packets for frame in decoder.decode(av.Packet(data))]
        self.assertGreater(float(np.sqrt(np.mean(np.concatenate(decoded, axis=1) ** 2))), .1)


if __name__ == '__main__':
    unittest.main()
