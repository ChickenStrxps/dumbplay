"""Headless Edge checks against disposable rooms, never the host desktop/game.

Install developer-only playwright, then: python tools/stream_smoke.py OUTPUT_DIR
Exercises actual browser decoding, WebRTC/Opus, forced relay, faults and recovery.
"""
import base64
import io
import json
from pathlib import Path
import queue
import random
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import types
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright
import numpy as np
import server
from realtime import Engine
from streaming import Encoder, Flow, packet, chunks


class SlowProxy:
    """Real byte pacing below WebSocket, independent of browser devtools support."""
    def __init__(self, target, rate=80000):
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                upstream = socket.create_connection(('127.0.0.1', target), timeout=3)
                upstream.settimeout(None)
                def upload():
                    try:
                        while data := self.request.recv(8192): upstream.sendall(data)
                    except OSError: pass
                    finally:
                        try: upstream.shutdown(socket.SHUT_WR)
                        except OSError: pass
                threading.Thread(target=upload, daemon=True).start()
                try:
                    while data := upstream.recv(4096):
                        time.sleep(len(data) / rate)
                        self.request.sendall(data)
                except OSError: pass
                finally: upstream.close()
        class TCP(socketserver.ThreadingTCPServer):
            daemon_threads = True
        self.http = TCP(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True); self.thread.start()
    def close(self):
        self.http.shutdown(); self.http.server_close(); self.thread.join()


class Fixture:
    def __init__(self, legacy=False, rtc=True, block_sockets=False):
        self.module = server
        self.temp = None
        if legacy:
            self.module = types.ModuleType('before_server')
            self.module.__file__ = str(ROOT / 'server.py')
            source = subprocess.check_output(['git', 'show', 'ed7908a:server.py'], cwd=ROOT)
            exec(compile(source, 'before_server.py', 'exec'), self.module.__dict__)
            self.temp = tempfile.TemporaryDirectory()
            self.module.WEB = Path(self.temp.name) / 'web'
            shutil.copytree(ROOT / 'web', self.module.WEB)
            (self.module.WEB / 'index.html').write_bytes(subprocess.check_output(['git', 'show', 'ed7908a:web/index.html'], cwd=ROOT))
        self.room = self.module.Room('stream-test', [self.module.Seat(0)], audio=True)
        self.flows = []
        flows = self.flows
        class MeasuredFlow(Flow):
            def __init__(self):
                super().__init__(); flows.append(self); self.max_pending = 0
            def prepare(self, picture):
                data = super().prepare(picture); self.max_pending = max(self.max_pending, len(self.pending)); return data
        server.Flow = MeasuredFlow
        import realtime
        realtime.Flow = MeasuredFlow
        self.room.game = dict(server.DEFAULT_GAME, name='Network test', tip='Disposable stream verification')
        self.room.gain = 10000
        self.room.seats[0].sound = 'f32'
        if rtc and not legacy:
            self.room.realtime = Engine(self.room, [])
        self.polls = 0
        handler = self.module.make_handler(self.room)
        original_get = handler.do_GET
        fixture = self
        def get(request):
            path = request.route()[0]
            if path == '/frame': fixture.polls += 1
            if path == '/ws' and block_sockets: request.reply(404)
            else: original_get(request)
        handler.do_GET = get
        self.http = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.http_thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.http_thread.start()
        self.url = f'http://127.0.0.1:{self.http.server_port}/stream-test'
        self.thread = threading.Thread(target=self.animate, daemon=True)
        self.thread.start()

    def animate(self):
        seat = self.room.seats[0]
        noise = np.random.default_rng(45).integers(0, 45, (320, 512, 3), dtype=np.uint8)
        noise += np.array([10, 25, 20], dtype=np.uint8)
        backdrop = Image.fromarray(noise)
        draw = ImageDraw.Draw(backdrop)
        draw.rectangle((16, 16, 495, 55), fill='#132c22')
        draw.text((28, 28), 'DUMBPLAY / STREAM CHECK', fill='#baf68a')
        draw.rectangle((0, 258, 511, 319), fill='#24432a')
        encoder = Encoder(); frame_number = 0
        start = time.monotonic(); next_audio = start; next_picture = start
        while not self.room.stop.is_set():
            now = time.monotonic()
            if now >= next_picture:
                image = backdrop.copy(); draw = ImageDraw.Draw(image)
                x = 64 + (frame_number % 60) * 5
                draw.rectangle((x, 210, x + 20, 257), fill='#d9ff85')
                data = io.BytesIO(); image.save(data, 'JPEG', quality=88); jpeg = data.getvalue()
                if self.module is server: seat.publish(jpeg, encoder.encode(jpeg, seat.seq + 1))
                else: seat.publish(jpeg)
                frame_number += 1; next_picture = now + 1 / 30
            if now >= next_audio:
                offset = int((now - start) * 44100)
                tone = np.sin((np.arange(882) + offset) * 2 * np.pi * 440 / 44100).astype('float32') * .00004
                data = np.repeat(tone, 2).astype('<f4').tobytes()
                with seat.lock: listeners = list(seat.listeners)
                for listener in listeners:
                    try: listener.put_nowait(data)
                    except queue.Full: pass
                next_audio = now + .02
            self.room.stop.wait(.002)

    def close(self):
        self.room.stop.set()
        if getattr(self.room, 'realtime', None): self.room.realtime.close()
        self.http.shutdown(); self.http.server_close(); self.http_thread.join(); self.thread.join()
        if self.temp: self.temp.cleanup()


def receiver_checks(page):
    print('Receiver: boot', flush=True)
    page.set_content('<canvas id="test"></canvas>')
    page.add_script_tag(path=str(ROOT / 'web/stream.js'))
    page.evaluate('''() => {
      window.receipts = []; window.drawn = [];
      window.receiver = new DumbStream.PictureReceiver(document.querySelector('canvas'), d => receipts.push(d), d => drawn.push(d.seq));
      window.feed = b64 => receiver.receive(Uint8Array.from(atob(b64), c => c.charCodeAt(0)).buffer);
    }''')
    image = Image.frombytes('RGB', (512, 320), random.Random(52).randbytes(512 * 320 * 3))
    original = image.copy(); encoder = Encoder()
    def encode(seq):
        out = io.BytesIO(); image.save(out, 'JPEG', quality=88); return encoder.encode(out.getvalue(), seq)
    first = encode(1)
    def send(data): page.evaluate('data => feed(data)', base64.b64encode(data).decode())
    def wait(seq): page.wait_for_function('seq => receiver.seq === seq', arg=seq, timeout=5000)
    send(packet(first)); wait(1); print('Receiver: initial frame', flush=True)
    ImageDraw.Draw(image).rectangle((0, 0, 31, 31), fill='red'); second = encode(2)
    send(packet(second, 1, first.size)); wait(2)
    image.paste(original.crop((0, 0, 64, 64)), (0, 0))
    ImageDraw.Draw(image).rectangle((128, 128, 159, 159), fill='green'); third = encode(3)
    # These patches include the tile that reverted even though the sender never saw receipt 2.
    update = packet(third, 1, first.size)
    for chunk in reversed(list(chunks(3, update))): send(chunk)
    wait(3); print('Receiver: cumulative/reordered frames', flush=True)
    expected = Image.open(io.BytesIO(third.jpeg)).convert('RGBA')
    actual = bytes(page.evaluate('Array.from(document.querySelector("canvas").getContext("2d").getImageData(0,0,512,320).data)'))
    # Browser JPEG and Pillow JPEG decoding may differ slightly, but patched pixels must not drift.
    diff = np.abs(np.frombuffer(actual, np.uint8).astype(int) - np.frombuffer(expected.tobytes(), np.uint8).astype(int))
    assert diff.max() <= 3, f'Pixel mismatch: {diff.max()}'
    # Old/out-of-order complete pictures must not roll the canvas backwards.
    send(packet(second)); page.wait_for_timeout(100); assert page.evaluate('receiver.seq') == 3
    # A corrupt region leaves the whole visible canvas untouched and requests full-frame mode.
    ImageDraw.Draw(image).rectangle((256, 128, 287, 159), fill='blue'); fourth = encode(4)
    damaged = bytearray(packet(fourth, 3, third.size)); damaged[-20:] = b'broken picture data!!'
    send(damaged); page.wait_for_timeout(300)
    assert page.evaluate('receiver.seq') == 3
    assert page.evaluate('receipts.some(d => d.resync && d.tiles === false)')
    send(packet(fourth)); wait(4)
    print('Receiver: corrupt tile recovered', flush=True)
    # An incomplete fragmented picture times out, then the next cumulative frame recovers.
    ImageDraw.Draw(image).rectangle((320, 128, 351, 159), fill='yellow'); fifth = encode(5)
    parts = list(chunks(5, packet(fifth)))
    for part in parts[:-1]: send(part)
    page.wait_for_timeout(1500)
    assert page.evaluate('receiver.parts.size') == 0
    send(packet(fifth, 4, fourth.size)); wait(5)
    print('Receiver: missing chunk recovered', flush=True)
    # A decoder promise which never settles cannot wedge the renderer.
    page.evaluate('() => { window.realDecode = window.createImageBitmap; window.createImageBitmap = () => new Promise(() => {}); }')
    ImageDraw.Draw(image).rectangle((384, 128, 415, 159), fill='white'); sixth = encode(6)
    send(packet(sixth)); page.wait_for_timeout(1800)
    assert page.evaluate('receiver.busy') is False
    page.evaluate('() => { window.createImageBitmap = window.realDecode; }')
    send(packet(sixth)); wait(6)
    print('Receiver: hung decoder recovered', flush=True)
    same = encoder.encode(sixth.jpeg, 7)
    send(packet(same, 6, sixth.size)); wait(7)
    page.evaluate('receiver.close()')
    return {'max_pixel_difference': int(diff.max()), 'recovery_cases': 5}


def main():
    output = Path(sys.argv[1]); output.mkdir(parents=True, exist_ok=True)
    results = {}; fixtures = []
    with sync_playwright() as p:
        print('Starting isolated headless Edge', flush=True)
        browser = p.chromium.launch(channel='msedge', headless=True, args=['--mute-audio', '--autoplay-policy=no-user-gesture-required'])
        browser_context = browser.new_context(viewport={'width': 1280, 'height': 900})
        print('Edge started', flush=True)
        try:
            page = browser_context.new_page()
            results['receiver'] = receiver_checks(page)
            cases = [('before', True, False), ('relay', False, False), ('direct', False, True), ('slow', False, False), ('stalled', False, True)]
            if len(sys.argv) > 2: cases = [case for case in cases if case[0] == sys.argv[2]]
            for name, legacy, rtc in cases:
                print('Room:', name, flush=True)
                fixture = Fixture(legacy=legacy, rtc=rtc, block_sockets=name == 'stalled'); fixtures.append(fixture)
                page = browser_context.new_page()
                if name == 'stalled':
                    page.add_init_script('''{
                      const create=RTCPeerConnection.prototype.createDataChannel;
                      RTCPeerConnection.prototype.createDataChannel=function(label,...args) {
                        const c=create.call(this,label,...args);
                        if(label==='picture') Object.defineProperty(c,'onmessage',{set() {},get(){return null;}});
                        return c;
                      };
                    }''')
                faults = []; page.on('pageerror', lambda error: faults.append(str(error)))
                proxy = SlowProxy(fixture.http.server_port) if name == 'slow' else None
                page.goto(f'http://127.0.0.1:{proxy.http.server_address[1]}/stream-test' if proxy else fixture.url)
                page.wait_for_function('document.querySelector("#status").dataset.state === "live"', timeout=35000)
                page.wait_for_timeout(1500)
                if name == 'stalled':
                    assert fixture.polls > 0
                    results['polling_recovery'] = {'requests': fixture.polls, 'status': page.locator('#status-text').inner_text()}
                elif not legacy:
                    assert page.evaluate('activeStream.path') == ('Direct' if rtc else 'Relay')
                    # Confirm input uses the active transport and stays in this disposable seat.
                    page.keyboard.down('z'); page.wait_for_timeout(150); assert 'KeyZ' in fixture.room.seats[0].held
                    page.keyboard.up('z'); page.wait_for_timeout(150); assert not fixture.room.seats[0].held
                    if name == 'slow':
                        page.evaluate('''() => { window.paintedCount=0; const paint=activeStream.onPaint; activeStream.onPaint=m=>{ paintedCount++; paint(m); }; }''')
                        initial = page.evaluate('activeStream.receiver.seq'); page.wait_for_timeout(12000)
                        assert page.evaluate('activeStream.receiver.seq') > initial + 5
                        flow = fixture.flows[0]
                        assert flow.max_pending <= 8
                        assert flow.rate < 250000, flow.rate
                        results['slow_link'] = {'rate_bytes_per_second': int(flow.rate), 'max_pending_pictures': flow.max_pending,
                                                'advanced_sequence': page.evaluate('activeStream.receiver.seq') - initial,
                                                'painted_pictures': page.evaluate('paintedCount')}
                        assert page.evaluate('paintedCount') > 8
                    page.locator('#sound').click(); page.wait_for_timeout(1500)
                    if rtc:
                        stats = page.evaluate('''async () => { const stats = await activeStream.pc.getStats();
                          return [...stats.values()].filter(s => s.type === 'inbound-rtp' && s.kind === 'audio').map(s => ({bytes:s.bytesReceived, packets:s.packetsReceived,energy:s.totalAudioEnergy})); }''')
                        assert stats and stats[0]['bytes'] > 1000, stats
                        rms = page.evaluate('''async () => { const a=activeStream.context.createAnalyser(); activeStream.audioSource.connect(a);
                          await new Promise(r=>setTimeout(r,300)); const s=new Float32Array(a.fftSize); a.getFloatTimeDomainData(s);
                          activeStream.audioSource.disconnect(a); return Math.sqrt(s.reduce((n,x)=>n+x*x,0)/s.length); }''')
                        tracks = [s.track for pc in fixture.room.realtime.peers.values() for s in pc.getSenders() if s.track]
                        assert rms > .01, {'audio_rms': rms, 'rtp': stats,
                          'host_tracks': [(t.kind, getattr(t, 'enabled', None), t.readyState, getattr(t, 'pts', None)) for t in tracks],
                          'browser': page.evaluate('({on:activeStream.soundOn,context:activeStream.context.state,track:activeStream.audioTrack?.readyState,muted:activeStream.audioTrack?.muted})')}
                        results['decoded_audio_rms'] = rms
                        results['opus_rtp'] = stats
                        # Deliberately lose complete updates and individual unordered chunks.
                        page.evaluate('''() => { const r=activeStream.receiver, receive=r.receive.bind(r); window.dropped=0;
                          r.receive=data=>{ const v=new DataView(data); if(v.getUint32(0)===0x44504332 && v.getUint32(4)%7===0) { dropped++; return; } return receive(data); }; }''')
                        seq = page.evaluate('activeStream.receiver.seq'); page.wait_for_timeout(4000)
                        assert page.evaluate('activeStream.receiver.seq') > seq + 20
                        assert page.evaluate('dropped') > 0
                        frames = []
                        for _ in range(12):
                            frames.append(Image.open(io.BytesIO(page.screenshot())).convert('RGB'))
                            page.wait_for_timeout(80)
                        frames[0].save(output / 'recovery.gif', save_all=True, append_images=frames[1:], duration=100, loop=0)
                        # Closing a successful direct connection must switch to the relay without reload.
                        page.evaluate('activeStream.pc.close()')
                        page.wait_for_function('activeStream?.path === "Relay" && activeStream.receiver.seq > 0', timeout=8000)
                        page.wait_for_timeout(1200)
                        assert page.evaluate('activeStream.audioNext > 0')
                    else:
                        page.wait_for_timeout(1000)
                        assert page.evaluate('activeStream.audioDecoder?.state') == 'configured'
                        assert page.evaluate('activeStream.audioNext > 0')
                    page.locator('#sound').click()
                page.screenshot(path=str(output / f'{name}.png'))
                results[name] = {'errors': faults, 'status': page.locator('#stats').inner_text(), 'sequence': fixture.room.seats[0].seq}
                assert not faults, faults
                page.close()
                if proxy: proxy.close()
                fixture.close(); fixtures.remove(fixture)
            (output / 'results.json').write_text(json.dumps(results, indent=2))
            print(json.dumps(results, indent=2), flush=True)
        finally:
            browser.close()
            for fixture in fixtures: fixture.close()


if __name__ == '__main__': main()
