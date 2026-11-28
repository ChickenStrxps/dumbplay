"""Optional WebRTC transport. Signalling stays behind the room's token and seat.

The low-latency mode sends H.264 over RTP. The original picture transport
uses an unordered, non-retransmitting data channel.
Audio uses WebRTC's Opus RTP track, or framed Opus over HTTP on Chromium.
"""
import asyncio
import concurrent.futures
from fractions import Fraction
import json
import queue
import threading
import time

from streaming import Flow, chunks


def pcm_frame(data, kind, gain, pts=0, format='flt'):
    import av
    import numpy as np
    samples = np.frombuffer(data, dtype='<f4' if kind == 'f32' else '<i2').astype('float32')
    samples *= gain if kind == 'f32' else gain / 32768
    np.clip(samples, -1, 1, out=samples)
    if format == 's16':
        samples = (samples * 32767).astype('int16')
    frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format=format, layout='stereo')
    frame.sample_rate = 44100
    frame.time_base = Fraction(1, 44100)
    frame.pts = pts
    return frame


class OpusEncoder:
    def __init__(self):
        import av
        self.codec = av.CodecContext.create('libopus', 'w')
        self.codec.sample_rate = 48000
        self.codec.layout = 'stereo'
        self.codec.format = 'flt'
        self.codec.bit_rate = 96000
        self.codec.time_base = Fraction(1, 48000)
        self.codec.options = {'application': 'lowdelay', 'frame_duration': '20'}
        self.resampler = av.AudioResampler(format='flt', layout='stereo', rate=48000)
        self.pts = 0

    def encode(self, data, kind, gain):
        frame = pcm_frame(data, kind, gain, self.pts)
        self.pts += frame.samples
        for converted in self.resampler.resample(frame):
            for packet in self.codec.encode(converted):
                yield max(0, int(packet.pts * 1_000_000 / 48000)), bytes(packet)


class Engine:
    def __init__(self, room, ice_servers):
        # Import only when enabled; the JPEG/WebSocket fallback needs no aiortc.
        import aiortc  # noqa: F401
        self.room, self.ice_servers = room, ice_servers
        self.loop = asyncio.new_event_loop()
        self.peers = {}
        self.offering = set()
        self.offer_lock = threading.Lock()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def offer(self, seat, client, sdp, generation=None):
        with self.offer_lock:
            if seat.index in self.offering:
                raise ValueError('Seat is already negotiating')
            self.offering.add(seat.index)
        future = asyncio.run_coroutine_threadsafe(self._offer(seat, client, sdp, generation), self.loop)
        try:
            return future.result(18)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise TimeoutError('WebRTC negotiation timed out') from None
        finally:
            with self.offer_lock:
                self.offering.discard(seat.index)

    def drop(self, seat):
        if self.loop.is_running():
            asyncio.run_coroutine_threadsafe(self._drop(seat.index), self.loop)

    async def _drop(self, index):
        peer = self.peers.pop(index, None)
        if peer:
            await peer.close()

    def close(self):
        async def all_peers():
            await asyncio.gather(*(pc.close() for pc in list(self.peers.values())))
            self.peers.clear()
        if self.loop.is_running():
            future = asyncio.run_coroutine_threadsafe(all_peers(), self.loop)
            try:
                future.result(4)
            except (TimeoutError, concurrent.futures.TimeoutError):
                future.cancel()
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(2)

    async def _offer(self, seat, client, sdp, generation):
        from aiortc import AudioStreamTrack, VideoStreamTrack, RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCRtpSender, RTCSessionDescription
        from aiortc.mediastreams import MediaStreamError
        room = self.room
        if not room.matches(seat, client, generation):
            raise ValueError('Seat expired')
        await self._drop(seat.index)
        if not room.matches(seat, client, generation):
            raise ValueError('Seat expired')
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[RTCIceServer(**item) for item in self.ice_servers]))
        self.peers[seat.index] = pc
        channels = {}
        flow = Flow()
        track = None
        native_video = room.video and any(line.startswith('m=video ') for line in sdp.splitlines())
        started = time.monotonic()

        class Video(VideoStreamTrack):
            def __init__(self):
                super().__init__()
                from video import H264
                self.encoder = H264()
                self.sequence = 0

            async def recv(self):
                while self.readyState == 'live' and room.matches(seat, client, generation):
                    with seat.lock:
                        frame = seat.raw
                    if frame is not None and frame[0] != self.sequence:
                        self.sequence, captured, image = frame
                        packets = await asyncio.to_thread(self.encoder.encode, image, captured)
                        if packets and room.matches(seat, client, generation):
                            return packets[0]
                    await asyncio.sleep(.004)
                raise MediaStreamError

        class Audio(AudioStreamTrack):
            def __init__(self):
                super().__init__()
                self.listener = queue.Queue(maxsize=4)
                self.enabled = False
                self.pending = b''
                self.pts = 0
                self.clock = None
                with seat.lock:
                    if room.matches(seat, client, generation):
                        seat.listeners.add(self.listener)

            async def recv(self):
                if self.readyState != 'live':
                    raise MediaStreamError
                if self.clock is None:
                    self.clock = time.monotonic()
                await asyncio.sleep(max(0, self.clock + self.pts / 44100 - time.monotonic()))
                if not room.matches(seat, client, generation):
                    raise MediaStreamError
                # Never replay stale sound after the event loop or network stalls.
                if time.monotonic() - self.clock - self.pts / 44100 > .1:
                    self.clock = time.monotonic() - self.pts / 44100
                    self.pending = b''
                kind = seat.sound or 'f32'
                size = 8 if kind == 'f32' else 4
                while True:
                    try:
                        self.pending += self.listener.get_nowait()
                    except queue.Empty:
                        break
                self.pending = self.pending[-882 * size * 4:]
                needed = 882 * size
                data = self.pending[:needed]
                self.pending = self.pending[needed:]
                if not self.enabled:
                    data = b''
                    self.pending = b''
                frame = pcm_frame(data.ljust(needed, b'\0'), kind, room.gain, self.pts, format='s16')
                self.pts += 882
                return frame

            def stop(self):
                with seat.lock:
                    seat.listeners.discard(self.listener)
                super().stop()

        @pc.on('datachannel')
        def on_channel(channel):
            if channel.label not in ('control', 'picture') or channel.label in channels:
                channel.close()
                return
            channels[channel.label] = channel
            if channel.label != 'control':
                return

            @channel.on('message')
            def message(raw):
                if not room.touch(seat, client, generation):
                    channel.close()
                    return
                try:
                    if not isinstance(raw, str) or len(raw) > 4096:
                        raise ValueError('Message too large')
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError('Invalid message')
                    if 'a' in data:
                        flow.receipt(data['a'])
                    if data.get('resync'):
                        if data.get('tiles') is False:
                            flow.tiles = False
                        flow.reset()
                    if 'sound' in data and track:
                        track.enabled = data['sound'] is True
                    if 'e' in data:
                        events = data['e']
                        if not isinstance(events, list) or len(events) > 64:
                            raise ValueError('Invalid input')
                        room.press(seat, [(str(code), bool(down)) for code, down in events], client, generation)
                    if 'p' in data:
                        channel.send(json.dumps({'p': float(data['p'])}))
                except (ValueError, TypeError, OverflowError):
                    channel.close()

        @pc.on('connectionstatechange')
        async def connection_state():
            if pc.connectionState in ('failed', 'closed'):
                if self.peers.get(seat.index) is pc:
                    self.peers.pop(seat.index, None)
                if track:
                    track.stop()
                if pc.connectionState != 'closed':
                    await pc.close()

        async def pump():
            last_status = 0
            try:
                while not room.stop.is_set() and pc.connectionState not in ('closed', 'failed'):
                    with seat.lock:
                        valid = room.matches(seat, client, generation) and time.monotonic() - seat.seen <= 20
                        snapshot, seq = seat.picture, seat.seq
                        if not native_video: seat.picture_wanted = time.monotonic()
                    if not valid:
                        break
                    control, picture = channels.get('control'), channels.get('picture')
                    if control and control.readyState == 'open' and (native_video or picture and picture.readyState == 'open'):
                        if not native_video and flow.ready(snapshot, picture.bufferedAmount):
                            data = flow.prepare(snapshot)
                            for part in chunks(snapshot.seq, data):
                                picture.send(part)
                        now = time.monotonic()
                        if now - last_status > .5:
                            control.send(json.dumps({'state': {'seq': seq, 'ready': bool(snapshot)}}))
                            last_status = now
                    elif time.monotonic() - started > 20:
                        break
                    await asyncio.sleep(.004)
            finally:
                if track:
                    track.stop()
                await pc.close()

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type='offer'))
            if native_video:
                sender = pc.addTrack(Video())
                for transceiver in pc.getTransceivers():
                    if transceiver.sender is sender:
                        transceiver.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('video').codecs
                                                         if c.mimeType.lower() == 'video/h264'])
            if room.has_audio(seat):
                track = Audio()
                sender = pc.addTrack(track)
                # Opus is negotiated by both sides; never send raw PCM over the internet.
                for transceiver in pc.getTransceivers():
                    if transceiver.sender is sender:
                        transceiver.setCodecPreferences([c for c in RTCRtpSender.getCapabilities('audio').codecs if c.mimeType.lower() == 'audio/opus'])
            await pc.setLocalDescription(await pc.createAnswer())
            if not room.matches(seat, client, generation) or self.peers.get(seat.index) is not pc:
                raise ValueError('Negotiation replaced')
            asyncio.create_task(pump())
            return {'sdp': pc.localDescription.sdp, 'type': pc.localDescription.type}
        except BaseException:
            if track:
                track.stop()
            if self.peers.get(seat.index) is pc:
                self.peers.pop(seat.index, None)
            await pc.close()
            raise
