/* Cumulative, atomic pictures. No partial patch ever reaches the visible canvas. */
(() => {
  'use strict';
  const MAX = 4 * 1024 * 1024;
  const AVC = {codec: 'avc1.42e01f', codedWidth: 848, codedHeight: 480, optimizeForLatency: true};
  const decodeImage = async blob => {
    if (window.createImageBitmap) return createImageBitmap(blob);
    const url = URL.createObjectURL(blob), img = new Image();
    try { img.src = url; await img.decode(); return img; }
    finally { URL.revokeObjectURL(url); }
  };
  const decode = async blob => {
    let expired = false, timer;
    try {
      return await Promise.race([decodeImage(blob).then(image => { if (expired) { image.close?.(); throw Error('Expired decode'); } return image; }),
        new Promise((_, reject) => { timer = setTimeout(() => { expired = true; reject(Error('Decode timed out')); }, 1500); })]);
    } finally { clearTimeout(timer); }
  };
  class PictureReceiver {
    constructor(canvas, send, painted) {
      this.canvas = canvas; this.send = send; this.painted = painted;
      this.seq = 0; this.parts = new Map(); this.bytes = 0; this.next = null;
      this.busy = false; this.closed = false; this.lastPaint = performance.now(); this.lastReset = -Infinity;
      this.stage = document.createElement('canvas');
      this.timer = setInterval(() => this.sweep(), 250);
    }
    recover(tiles = true) {
      if (this.closed || performance.now() - this.lastReset < 300) return;
      this.lastReset = performance.now(); this.send({resync: true, tiles});
    }
    sweep() {
      for (const [seq, part] of this.parts) if (performance.now() - part.at > 1200) {
        this.parts.delete(seq); this.bytes -= part.bytes; this.recover();
      }
      if (this.hostSeq > this.seq && performance.now() - this.lastPaint > 1500) this.recover();
    }
    state(value) { this.hostSeq = value.seq; this.sweep(); }
    close() { this.closed = true; clearInterval(this.timer); this.parts.clear(); this.next = null; this.bytes = 0; }
    async receive(raw) {
      try {
        const data = raw instanceof Blob ? await raw.arrayBuffer() : raw;
        if (this.closed || !(data instanceof ArrayBuffer) || data.byteLength < 4 || data.byteLength > MAX) return;
        const view = new DataView(data);
        if (view.getUint32(0) === 0x44504332) { // DPC2: bounded application chunks, below SCTP's message limit.
          if (data.byteLength < 12 || data.byteLength > 12012) throw Error('Chunk size');
          const seq = view.getUint32(4), index = view.getUint16(8), count = view.getUint16(10);
          if (!count || count > Math.ceil(MAX / 12000) || index >= count) throw Error('Chunk count');
          let part = this.parts.get(seq);
          if (!part) {
            if (this.parts.size >= 8 || this.bytes > MAX * 2) { this.parts.clear(); this.bytes = 0; this.recover(); }
            part = {at: performance.now(), count, chunks: new Map(), bytes: 0}; this.parts.set(seq, part);
          }
          if (part.count !== count) throw Error('Chunk mismatch');
          if (!part.chunks.has(index)) {
            const bytes = new Uint8Array(data, 12); part.chunks.set(index, bytes); part.bytes += bytes.length; this.bytes += bytes.length;
          }
          if (part.bytes > MAX) throw Error('Frame size');
          if (part.chunks.size !== count) return;
          const joined = new Uint8Array(part.bytes); let offset = 0;
          for (let n = 0; n < count; n++) { joined.set(part.chunks.get(n), offset); offset += part.chunks.get(n).length; }
          this.parts.delete(seq); this.bytes -= part.bytes;
          this.enqueue(joined.buffer);
        } else this.enqueue(data);
      } catch { this.recover(); }
    }
    enqueue(data) {
      const view = new DataView(data), size = view.getUint32(0);
      if (!size || size > 64000 || size + 4 > data.byteLength) throw Error('Header size');
      const meta = JSON.parse(new TextDecoder().decode(new Uint8Array(data, 4, size)));
      if (meta.v !== 2 || !Number.isSafeInteger(meta.seq) || meta.seq < 1 || !Number.isSafeInteger(meta.base) || meta.base < 0 ||
          !Number.isInteger(meta.w) || !Number.isInteger(meta.h) || meta.w < 1 || meta.h < 1 || meta.w > 1280 || meta.h > 720 ||
          typeof meta.full !== 'boolean' || !Array.isArray(meta.tiles) || meta.tiles.length > 240) throw Error('Invalid picture');
      if (meta.seq < this.seq || (meta.seq === this.seq && !meta.full)) { this.send({a: this.seq}); return; }
      if (!this.next || meta.seq >= this.next.meta.seq) this.next = {meta, payload: new Uint8Array(data, size + 4)};
      if (!this.busy) void this.drain();
    }
    async drain() {
      this.busy = true;
      try {
        while (this.next && !this.closed) {
          const {meta, payload} = this.next; this.next = null;
          if (meta.seq < this.seq) continue;
          if (!meta.full && (meta.base > this.seq || !this.seq || this.canvas.width !== meta.w || this.canvas.height !== meta.h)) { this.recover(); continue; }
          const images = [];
          try {
            const boxes = [];
            if (meta.full) boxes.push([0, 0, meta.w, meta.h, payload.length]);
            else boxes.push(...meta.tiles);
            let offset = 0;
            for (const box of boxes) {
              if (!Array.isArray(box) || box.length !== 5 || !box.every(Number.isInteger)) throw Error('Invalid tile');
              const [x, y, right, bottom, length] = box;
              if (x < 0 || y < 0 || right <= x || bottom <= y || right > meta.w || bottom > meta.h || length < 1 || offset + length > payload.length) throw Error('Tile bounds');
              const image = await decode(new Blob([payload.subarray(offset, offset + length)], {type: meta.full ? 'image/jpeg' : 'image/webp'}));
              images.push(image); offset += length;
              if (image.width !== right - x || image.height !== bottom - y) throw Error('Tile dimensions');
              if (this.closed) return;
            }
            if (offset !== payload.length) throw Error('Trailing picture data');
            this.stage.width = meta.w; this.stage.height = meta.h;
            const ctx = this.stage.getContext('2d', {alpha: false});
            if (!meta.full) ctx.drawImage(this.canvas, 0, 0);
            boxes.forEach(([x, y], i) => ctx.drawImage(images[i], x, y));
            // Commit once, only after every region decoded and validated.
            if (this.canvas.width !== meta.w || this.canvas.height !== meta.h) { this.canvas.width = meta.w; this.canvas.height = meta.h; }
            this.canvas.getContext('2d', {alpha: false}).drawImage(this.stage, 0, 0);
            this.seq = meta.seq; this.lastPaint = performance.now(); this.send({a: this.seq}); this.painted(meta);
          } catch { this.recover(false); }
          finally { images.forEach(image => image.close?.()); }
        }
      } finally { this.busy = false; }
    }
  }

  class VideoReceiver {
    constructor(paint, send, failed) {
      this.key = true;
      this.send = send;
      this.decoder = new VideoDecoder({output: frame => {
        try { paint(frame, frame.displayWidth, frame.displayHeight); this.send({a: frame.timestamp}); }
        finally { frame.close(); }
      }, error: failed});
      this.decoder.configure(AVC);
    }
    receive(data) {
      if (this.decoder.state !== 'configured' || data.byteLength <= 5 || data.byteLength > MAX) return;
      try {
        const view = new DataView(data), key = view.getUint8(4) === 1;
        if (this.decoder.decodeQueueSize > 5) this.recover();
        if (this.key && !key) return;
        this.decoder.decode(new EncodedVideoChunk({type: key ? 'key' : 'delta', timestamp: view.getUint32(0),
          data: new Uint8Array(data, 5)}));
        this.key = false;
      } catch { this.recover(); }
    }
    recover() {
      if (this.key || this.decoder.state === 'closed') return;
      this.decoder.reset(); this.decoder.configure(AVC); this.key = true;
      this.send({resync: true});
    }
    close() { if (this.decoder.state !== 'closed') this.decoder.close(); }
  }

  class Session {
    constructor(options) {
      Object.assign(this, options); this.stopped = false; this.channel = null; this.socket = null;
      this.receiver = new PictureReceiver(this.canvas, data => this.send(data), meta => { this.lastFrame = performance.now(); this.onPaint(meta); });
      this.lastFrame = performance.now(); this.context = null; this.soundOn = false;
      this.finished = new Promise(resolve => { this.resolve = resolve; });
    }
    send(data) {
      const target = this.channel?.readyState === 'open' ? this.channel : this.socket?.readyState === 1 ? this.socket : null;
      if (!target || target.bufferedAmount > 32000) return false;
      try { target.send(JSON.stringify(data)); return true; } catch { return false; }
    }
    message(raw) {
      try {
        const data = JSON.parse(raw);
        if (data.p) this.onPing(Math.round(performance.now() - data.p));
        if (data.state) {
          this.hostReady = data.state.ready;
          this.receiver.state(data.state);
          if (!data.state.ready) this.onState('starting');
        }
      } catch { this.receiver.recover(); }
    }
    async start() {
      this.timer = setInterval(() => this.send({p: performance.now()}), 1000);
      if (this.rtc && window.RTCPeerConnection) {
        try { await this.connectRTC(); } catch { this.pc?.close(); this.pc = null; this.channel = null; }
      }
      if (!this.channel && !this.stopped) await this.connectSocket();
      return this.finished;
    }
    async connectRTC() {
      const pc = this.pc = new RTCPeerConnection({iceServers: this.ice});
      const control = pc.createDataChannel('control');
      const codecs = window.RTCRtpReceiver?.getCapabilities?.('video')?.codecs.filter(c => c.mimeType.toLowerCase() === 'video/h264');
      const nativeVideo = this.video && codecs?.length && HTMLVideoElement.prototype.requestVideoFrameCallback;
      const picture = nativeVideo ? null : pc.createDataChannel('picture', {ordered: false, maxRetransmits: 0});
      if (picture) { picture.binaryType = 'arraybuffer'; picture.onmessage = e => void this.receiver.receive(e.data); }
      else pc.addTransceiver('video', {direction: 'recvonly'}).setCodecPreferences(codecs);
      control.onmessage = e => this.message(e.data);
      pc.addTransceiver('audio', {direction: 'recvonly'});
      pc.ontrack = e => {
        if (e.track.kind === 'video') {
          if ('jitterBufferTarget' in e.receiver) e.receiver.jitterBufferTarget = 0;
          this.bindVideo(e.track);
        } else { this.audioTrack = e.track; this.bindAudio(); }
      };
      let active = false;
      const fallback = () => {
        if (!active || this.stopped) return;
        active = false; this.channel = null; this.pc = null; this.audioTrack = null;
        this.audioSource?.disconnect(); this.audioSource = null;
        this.playout?.pause(); if (this.playout) this.playout.srcObject = null; this.playout = null;
        this.clearVideo(); pc.close(); void this.connectSocket();
      };
      control.onclose = fallback;
      if (picture) picture.onclose = fallback;
      const ready = new Promise((resolve, reject) => {
        const opened = () => { if (control.readyState === 'open' && (!picture || picture.readyState === 'open')) resolve(); };
        control.onopen = opened;
        if (picture) picture.onopen = opened;
        pc.onconnectionstatechange = () => {
          if (['failed', 'closed'].includes(pc.connectionState)) {
            reject(Error('Direct connection unavailable'));
            fallback();
          }
          if (pc.connectionState === 'disconnected') setTimeout(() => { if (pc.connectionState !== 'connected') fallback(); }, 2000);
        };
      });
      // Attach a rejection handler before the first await, including early ICE failure.
      ready.catch(() => {});
      const abort = this.offerAbort = new AbortController();
      const deadline = setTimeout(() => abort.abort(), 14000);
      try {
        await pc.setLocalDescription(await pc.createOffer());
        if (pc.iceGatheringState !== 'complete') await new Promise(resolve => {
          const timer = setTimeout(resolve, 3500);
          pc.addEventListener('icegatheringstatechange', () => { if (pc.iceGatheringState === 'complete') { clearTimeout(timer); resolve(); } });
        });
        if (this.stopped || abort.signal.aborted) throw Error('Stopped');
        const res = await fetch(this.base + '/offer', {method: 'POST', headers: {'Content-Type': 'application/json'}, cache: 'no-store', signal: abort.signal,
          body: JSON.stringify({client: this.client, seat: this.seat, generation: this.generation, type: 'offer', sdp: pc.localDescription.sdp})});
        if (!res.ok) throw Error('Direct connection unavailable');
        await pc.setRemoteDescription(await res.json());
        await Promise.race([ready, new Promise((_, reject) => abort.signal.addEventListener('abort', () => reject(Error('Direct connection timed out')), {once: true}))]);
        if (this.stopped || abort.signal.aborted) throw Error('Stopped');
        this.channel = control; active = true; this.path = nativeVideo ? 'Direct H.264' : 'Direct';
        this.lastFrame = performance.now(); this.onOpen(); this.send({sound: this.soundOn}); this.bindAudio();
        // A live control channel with stuck/lost picture traffic must fall back too.
        this.rtcWatch = setInterval(() => {
          if (nativeVideo ? this.hostReady && performance.now() - this.lastFrame > 3500
            : this.receiver.hostSeq > this.receiver.seq && performance.now() - this.receiver.lastPaint > 5000) pc.close();
        }, 1000);
      } finally { clearTimeout(deadline); }
    }
    paintVideo(frame, width, height) {
      if (this.stopped || !width || !height) return;
      if (this.canvas.width !== width || this.canvas.height !== height) {
        this.canvas.width = width; this.canvas.height = height;
      }
      this.canvas.getContext('2d').drawImage(frame, 0, 0);
      this.lastFrame = performance.now(); this.onPaint();
    }
    bindVideo(track) {
      const video = this.videoElement = document.createElement('video');
      video.muted = video.autoplay = video.playsInline = true;
      video.srcObject = new MediaStream([track]);
      const draw = () => {
        if (this.videoElement !== video) return;
        this.paintVideo(video, video.videoWidth, video.videoHeight);
        video.requestVideoFrameCallback(draw);
      };
      video.requestVideoFrameCallback(draw);
      void video.play().catch(() => {});
    }
    clearVideo() {
      if (this.videoElement) {
        this.videoElement.pause(); this.videoElement.srcObject = null; this.videoElement = null;
      }
    }
    async connectSocket(allowVideo = true) {
      if (this.stopped || this.socket) return;
      clearInterval(this.rtcWatch); this.clearVideo();
      let useVideo = false;
      if (allowVideo && this.video && window.VideoDecoder) {
        try { useVideo = (await VideoDecoder.isConfigSupported(AVC)).supported; } catch {}
      }
      if (this.stopped || this.socket) return;
      this.receiver.close();
      this.receiver = new PictureReceiver(this.canvas, data => this.send(data), meta => { this.lastFrame = performance.now(); this.onPaint(meta); });
      const socket = this.socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${this.base}/ws?v=${useVideo ? 3 : 2}&${this.query}`);
      const downgrade = () => {
        if (this.stopped || this.socket !== socket) return;
        this.socket = null; socket.close(); this.videoReceiver?.close(); this.videoReceiver = null;
        this.audioAbort?.abort(); clearInterval(this.relayWatch); void this.connectSocket(false);
      };
      if (useVideo) {
        this.videoReceiver = new VideoReceiver((...frame) => this.paintVideo(...frame), data => this.send(data), downgrade);
        this.lastFrame = performance.now();
        this.relayWatch = setInterval(() => {
          if (this.hostReady && performance.now() - this.lastFrame > 3500) downgrade();
        }, 1000);
      }
      socket.binaryType = 'arraybuffer';
      socket.onopen = () => { this.path = useVideo ? 'Relay H.264' : 'Relay'; this.onOpen(); if (this.soundOn) void this.startAudioFallback(); };
      socket.onmessage = e => {
        if (this.socket !== socket) return;
        if (typeof e.data === 'string') this.message(e.data);
        else if (useVideo) this.videoReceiver.receive(e.data);
        else void this.receiver.receive(e.data);
      };
      socket.onclose = e => {
        if (this.socket !== socket) return;
        if (e.code === 4010) this.onLost();
        else if (useVideo) { downgrade(); return; }
        this.close();
      };
    }
    bindAudio() {
      if (!this.context || !this.audioTrack || !this.pc) return;
      // Chromium needs a playing media element to pull a remote track. Keep it
      // muted: the AudioContext is the only audible path and controls volume.
      const stream = new MediaStream([this.audioTrack]);
      if (!this.playout) {
        this.playout = new Audio(); this.playout.muted = true; this.playout.autoplay = true;
        this.playout.srcObject = stream; void this.playout.play().catch(() => this.onAudioError());
      }
      this.audioSource?.disconnect();
      this.audioSource = this.context.createMediaStreamSource(stream);
      this.audioSource.connect(this.context.destination);
    }
    async setSound(on) {
      this.soundOn = on;
      this.send({sound: on});
      if (!on) {
        this.audioAbort?.abort(); this.audioDecoder?.close(); this.audioDecoder = null;
        this.audioSource?.disconnect(); this.audioSource = null;
        this.playout?.pause(); if (this.playout) this.playout.srcObject = null; this.playout = null;
        if (this.context) await this.context.close(); this.context = null; return;
      }
      if (!this.context) this.context = new (window.AudioContext || window.webkitAudioContext)({latencyHint: 'interactive'});
      await this.context.resume();
      if (this.pc) this.bindAudio();
      else void this.startAudioFallback();
    }
    scheduleAudio(left, right, rate) {
      const ctx = this.context;
      if (!ctx || ctx.state === 'closed') return;
      const buffer = ctx.createBuffer(2, left.length, rate); buffer.copyToChannel(left, 0); buffer.copyToChannel(right, 1);
      const now = ctx.currentTime;
      if (!this.audioNext || this.audioNext < now || this.audioNext > now + .18) this.audioNext = now + .04;
      const source = ctx.createBufferSource(); source.buffer = buffer; source.connect(ctx.destination); source.start(this.audioNext);
      this.audioNext += buffer.duration;
    }
    async startAudioFallback() {
      this.audioAbort?.abort();
      const abort = this.audioAbort = new AbortController(); this.audioNext = 0;
      let decoder = null;
      try {
        const opus = !!window.AudioDecoder;
        if (opus) {
          decoder = this.audioDecoder = new AudioDecoder({output: frame => {
            try {
              const left = new Float32Array(frame.numberOfFrames), right = new Float32Array(frame.numberOfFrames);
              frame.copyTo(left, {planeIndex: 0, format: 'f32-planar'}); frame.copyTo(right, {planeIndex: 1, format: 'f32-planar'});
              this.scheduleAudio(left, right, frame.sampleRate);
            } finally { frame.close(); }
          }, error: () => abort.abort()});
          decoder.configure({codec: 'opus', sampleRate: 48000, numberOfChannels: 2});
        }
        const res = await fetch(`${this.base}/audio?${this.query}${opus ? '&codec=opus' : ''}`, {cache: 'no-store', signal: abort.signal});
        if (!res.ok) throw Error('Sound unavailable');
        const [kind, gain] = res.headers.get('X-Audio').split(';');
        let tail = new Uint8Array(0); const reader = res.body.getReader();
        while (this.soundOn && !abort.signal.aborted) {
          const {done, value} = await reader.read(); if (done) break;
          const bytes = new Uint8Array(tail.length + value.length); bytes.set(tail); bytes.set(value, tail.length);
          const view = new DataView(bytes.buffer); let offset = 0;
          if (opus) {
            while (offset + 12 <= bytes.length) {
              const size = view.getUint32(offset), timestamp = Number(view.getBigUint64(offset + 4));
              if (size > 8192) throw Error('Invalid sound packet');
              if (offset + 12 + size > bytes.length) break;
              if (decoder.decodeQueueSize > 6) { decoder.reset(); decoder.configure({codec: 'opus', sampleRate: 48000, numberOfChannels: 2}); }
              decoder.decode(new EncodedAudioChunk({type: 'key', timestamp, data: bytes.subarray(offset + 12, offset + 12 + size)})); offset += 12 + size;
            }
          } else {
            const float = kind === 'f32', size = float ? 8 : 4, count = Math.floor(bytes.length / size);
            const left = new Float32Array(count), right = new Float32Array(count), scale = float ? +gain : +gain / 32768;
            for (let i = 0; i < count; i++) {
              left[i] = Math.max(-1, Math.min(1, (float ? view.getFloat32(i * size, true) : view.getInt16(i * size, true)) * scale));
              right[i] = Math.max(-1, Math.min(1, (float ? view.getFloat32(i * size + 4, true) : view.getInt16(i * size + 2, true)) * scale));
            }
            if (count) this.scheduleAudio(left, right, 44100); offset = count * size;
          }
          tail = bytes.slice(offset); if (tail.length > 20000) throw Error('Sound buffer exceeded');
        }
      } catch (error) { if (!abort.signal.aborted && this.soundOn) this.onAudioError(); }
      finally { if (decoder && decoder.state !== 'closed') decoder.close(); if (this.audioDecoder === decoder) this.audioDecoder = null; }
    }
    close() {
      if (this.stopped) return;
      this.stopped = true; clearInterval(this.timer); clearInterval(this.rtcWatch); this.offerAbort?.abort();
      clearInterval(this.relayWatch); this.clearVideo(); this.videoReceiver?.close();
      this.receiver.close(); this.channel = null; this.socket?.close(); this.pc?.close();
      void this.setSound(false); this.resolve();
    }
  }
  window.DumbStream = {PictureReceiver, Session};
})();
