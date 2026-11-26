"""Local, token-protected game room. Each player gets a seat: one background
window, streamed to their browser and driven by their own controls.
Windows host required for capture and input."""
import argparse
import base64
import hashlib
import io
import json
import math
import os
import queue
import re
import secrets
import struct
import subprocess
import threading
import time
import zlib
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from streaming import Encoder, Flow

ROOT = Path(__file__).resolve().parent
WEB = ROOT / 'web'
SEAT_TIMEOUT = 20  # seconds without hearing from a player before a seat frees up
MAX_FPS = 60
WINDOW = 3  # fewest frames a player may have on the way at once; beyond the limit, older frames are skipped
HOST_LEVEL = 1e-4  # launched games play this quietly on the host's own speakers (-80 dB)
TYPES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css', '.js': 'text/javascript', '.ttf': 'font/ttf', '.txt': 'text/plain'}

# Browser KeyboardEvent.code -> Windows virtual key. Anything else is refused,
# so a player can never send system shortcuts such as Alt, Win or the F-keys.
VK = {'ArrowLeft': 0x25, 'ArrowUp': 0x26, 'ArrowRight': 0x27, 'ArrowDown': 0x28, 'Enter': 0x0D, 'Escape': 0x1B,
      'Space': 0x20, 'Backspace': 0x08, 'Tab': 0x09, 'ShiftLeft': 0x10, 'ShiftRight': 0x10, 'ControlLeft': 0x11,
      'ControlRight': 0x11, 'Period': 0xBE, 'Comma': 0xBC, 'Minus': 0xBD, 'Equal': 0xBB, 'Slash': 0xBF,
      'Semicolon': 0xBA, 'Quote': 0xDE, 'Delete': 0x2E}
VK.update({f'Key{c}': ord(c) for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'})
VK.update({f'Digit{d}': ord(d) for d in '0123456789'})
EXTENDED = {0x25, 0x26, 0x27, 0x28, 0x2E}

DEFAULT_GAME = {
    'name': 'Shared window',
    'tip': 'The host chose a window to share. Your keys go to that window only.',
    'actions': [{'label': 'Select', 'key': 'Enter', 'pad': 0}, {'label': 'Back', 'key': 'Escape', 'pad': 1}],
}


def load_game(name):
    """Read a game profile by bundled name (games/NAME.json) or by path."""
    path = Path(name)
    if not path.suffix: path = ROOT / 'games' / (name + '.json')
    game = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(game.get('name'), str) or not isinstance(game.get('actions'), list): raise ValueError('Game profile needs a name and actions')
    for action in game['actions']:
        if action.get('key') not in VK: raise ValueError(f"Unsupported key in profile: {action.get('key')}")
    return game


@dataclass(frozen=True)
class CatalogGame:
    id: str
    name: str
    executable: Path
    working_directory: Path

    def player_info(self):
        """Report current availability without exposing local launch details."""
        try:
            available = self.executable.is_file() and self.working_directory.is_dir()
        except OSError:
            available = False
        return {'id': self.id, 'name': self.name, 'available': available}


def catalog_path(value, field):
    path = Path(value) if isinstance(value, str) and '\0' not in value else None
    if path is None or not path.is_absolute():
        raise ValueError(f'{field} must be an absolute path')
    return path


def load_catalog(path):
    """Read a host-owned catalog. Checking it never launches a game."""
    catalog = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(catalog, dict) or set(catalog) != {'games'} or not isinstance(catalog['games'], list):
        raise ValueError('Catalog must be a JSON object with a games array')
    games = {}
    for index, entry in enumerate(catalog['games'], start=1):
        label = f'Game {index}'
        if not isinstance(entry, dict) or set(entry) - {'id', 'name', 'executable', 'working_directory'}:
            raise ValueError(f'{label} must be an object with id, name, executable and optional working_directory')
        game_id = entry.get('id')
        name = entry.get('name')
        if not isinstance(game_id, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', game_id):
            raise ValueError(f'{label} id must start with a lowercase letter or digit and use up to 64 lowercase letters, digits or hyphens')
        if game_id in games:
            raise ValueError(f'{label} duplicates id "{game_id}"')
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f'{label} name must be a non-empty string')
        executable = catalog_path(entry.get('executable'), f'{label} executable')
        working_directory = executable.parent
        if 'working_directory' in entry:
            working_directory = catalog_path(entry['working_directory'], f'{label} working_directory')
        games[game_id] = CatalogGame(game_id, name.strip(), executable, working_directory)
    return games


def catalog_info(catalog):
    return {'games': [game.player_info() for game in catalog.values()]}


def room_token(path=None):
    """Optionally preserve an invitation across an intentional host restart."""
    if path is None: return secrets.token_urlsafe(24)
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open('x', encoding='ascii') as file:
            file.write(secrets.token_urlsafe(24))
    except FileExistsError: pass
    token = target.read_text(encoding='ascii').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', token): raise ValueError('Invalid token file: expected a URL-safe invitation token')
    return token


class Seat:
    def __init__(self, index, title=None, exe=None):
        self.index, self.title, self.exe = index, title, exe
        self.hwnd = self.proc = None
        self.frame, self.seq = b'', 0
        self.picture = None
        self.cond = threading.Condition()
        self.owner, self.seen = None, 0.0
        self.held = set()
        self.pending = []
        self.listeners = set()
        self.sound = None  # 'f32' or 's16' once the audio helper is connected
        self.started = 0.0
        self.lock = threading.Lock()
        self.keys = threading.Lock()  # keeps key messages in order across threads

    def publish(self, frame, picture=None):
        with self.cond:
            self.frame = frame; self.picture = picture; self.seq += 1; self.cond.notify_all()

    def wait_frame(self, after, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.seq != after and self.frame, timeout)
            return (self.seq, self.frame) if self.seq != after else (after, b'')


class Room:
    def __init__(self, token, seats, game=None, park=True, audio=False, *, catalog=None):
        self.token, self.seats, self.game, self.park, self.audio = token, seats, game or DEFAULT_GAME, park, audio
        self.catalog = catalog
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.restored = threading.Event()
        self.job = self.front = None
        self.gain = 1
        self.quieted = set()  # process IDs confirmed quiet on the host's speakers
        self.realtime = None

    def sweep(self, now=None):
        """Free seats whose player has gone quiet, letting go of any keys they held."""
        now = time.monotonic() if now is None else now
        with self.lock:
            for seat in self.seats:
                if seat.owner and now - seat.seen > SEAT_TIMEOUT: self._release(seat)

    def join(self, client, want=None, now=None):
        """Give this browser its seat back, else the one it asks for, else the first free one. None when full."""
        now = time.monotonic() if now is None else now
        self.sweep(now)
        with self.lock:
            free = [s for s in self.seats if not s.owner]
            seat = next((s for s in self.seats if s.owner == client), None) or next((s for s in free if s.index + 1 == want), None) or next(iter(free), None)
            if seat: seat.owner, seat.seen = client, now
            return seat

    def leave(self, client):
        with self.lock:
            for seat in self.seats:
                if seat.owner == client: self._release(seat)

    def _release(self, seat):
        seat.owner = None
        if self.realtime: self.realtime.drop(seat)
        with seat.lock:
            seat.pending.extend((code, False) for code in sorted(seat.held)); seat.held.clear()

    def owned(self, index, client):
        if not 0 <= index < len(self.seats): return None
        seat = self.seats[index]
        return seat if client and seat.owner == client else None

    def press(self, seat, events):
        """Pass key changes to a seat's window straight away, dropping repeats and unknown keys."""
        with seat.lock:
            for code, down in events:
                if code not in VK or len(seat.pending) > 200: continue
                if bool(down) == (code in seat.held): continue
                (seat.held.add if down else seat.held.discard)(code)
                seat.pending.append((code, bool(down)))
        if seat.hwnd: send_keys(seat)  # no waiting for the next captured frame

    def summary(self):
        return [{'seat': s.index + 1, 'taken': bool(s.owner), 'ready': bool(s.frame)} for s in self.seats]


def find_window(seat):
    import win32gui, win32process
    if seat.title: return win32gui.FindWindow(None, seat.title)
    if not seat.proc: return 0
    found = []
    def visit(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == seat.proc.pid: found.append(hwnd)
    win32gui.EnumWindows(visit, None)
    return found[0] if found else 0


def make_job():
    """A job that closes every program the room started when the room itself ends, however it ends."""
    import win32job
    job = win32job.CreateJobObject(None, '')
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits['BasicLimitInformation']['LimitFlags'] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    return job


def start(room, path, show):
    import win32job
    info = subprocess.STARTUPINFO()
    if show is not None: info.dwFlags, info.wShowWindow = subprocess.STARTF_USESHOWWINDOW, show
    proc = subprocess.Popen([path], cwd=str(Path(path).parent), startupinfo=info)
    if room.job: win32job.AssignProcessToJobObject(room.job, int(proc._handle))
    return proc


def launch(room, seat):
    """Start the seat's game minimised and inactive so it does not take focus."""
    seat.proc = start(room, seat.exe, 7 if room.park else None)


def keep_parked(room, seat):
    """Hold a launched game off every monitor, out of the taskbar and Alt+Tab, and hand
    focus back if it grabs it. Games often re-centre themselves while starting, so this
    runs on every pass rather than once."""
    import win32api, win32con, win32gui, win32process
    hwnd, front = seat.hwnd, win32gui.GetForegroundWindow()
    if front == hwnd:
        # Windows only lets the foreground thread hand focus on, so borrow the game's input queue to do it.
        target = room.front if room.front and win32gui.IsWindow(room.front) else win32gui.GetShellWindow()
        mine, theirs = win32api.GetCurrentThreadId(), win32process.GetWindowThreadProcessId(hwnd)[0]
        try:
            win32process.AttachThreadInput(mine, theirs, True)
            try: win32gui.SetForegroundWindow(target)
            finally: win32process.AttachThreadInput(mine, theirs, False)
        except Exception: pass
    elif front and win32process.GetWindowThreadProcessId(front)[1] not in {other.proc.pid for other in room.seats if other.proc}: room.front = front
    spot = (win32api.GetSystemMetrics(76) - 4000, win32api.GetSystemMetrics(77) - 4000 - 2000 * seat.index)
    if win32gui.IsIconic(hwnd) or win32gui.GetWindowRect(hwnd)[:2] != spot:
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, (style | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW) & ~win32con.WS_EX_APPWINDOW)
        if win32gui.IsIconic(hwnd): win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        win32gui.SetWindowPos(hwnd, win32con.HWND_BOTTOM, spot[0], spot[1], 0, 0, win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)


def grab(hwnd):
    """Return the window's client area as a PIL image, even when it is covered or off-screen."""
    import ctypes
    import win32gui, win32ui
    from PIL import Image
    _, _, width, height = win32gui.GetClientRect(hwnd)
    if width <= 0 or height <= 0 or win32gui.IsIconic(hwnd): return None
    src = dc = mem = bitmap = None
    try:
        src = win32gui.GetDC(hwnd)
        dc = win32ui.CreateDCFromHandle(src)
        mem = dc.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(dc, width, height)
        mem.SelectObject(bitmap)
        if not ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 3): return None
        return Image.frombuffer('RGB', (width, height), bitmap.GetBitmapBits(True), 'raw', 'BGRX', 0, 1)
    except win32ui.error: return None  # not drawable yet, or closing
    finally:
        for release in (lambda: bitmap and win32gui.DeleteObject(bitmap.GetHandle()), lambda: mem and mem.DeleteDC(),
                        lambda: dc and dc.DeleteDC(), lambda: src and win32gui.ReleaseDC(hwnd, src)):
            try: release()
            except Exception: pass  # the window can vanish or change size mid-capture


def send_keys(seat):
    import ctypes
    import win32con, win32gui
    with seat.keys:
        with seat.lock: events, seat.pending = seat.pending, []
        for code, down in events:
            vk = VK[code]
            lparam = 1 | ctypes.windll.user32.MapVirtualKeyW(vk, 0) << 16 | (1 << 24 if vk in EXTENDED else 0)
            if not down: lparam |= 0xC0000000
            win32gui.PostMessage(seat.hwnd, win32con.WM_KEYDOWN if down else win32con.WM_KEYUP, vk, lparam)


def run_seat(room, seat):
    """Capture one seat's window and deliver its player's keys until the room stops."""
    import ctypes
    import win32gui
    ctypes.windll.user32.SetProcessDPIAware()
    last = None
    encoder = Encoder()
    while not room.stop.is_set():
        started = time.monotonic()
        try:
            room.sweep()
            if seat.exe and (seat.proc is None or seat.proc.poll() is not None):
                seat.hwnd = None
                if started - seat.started < 5: room.stop.wait(.5); continue  # do not spin if the game keeps exiting
                seat.started = started; launch(room, seat)
            if not seat.hwnd or not win32gui.IsWindow(seat.hwnd):
                seat.hwnd = find_window(seat) or None
            if not seat.hwnd:
                if seat.frame: seat.publish(b'')
                with seat.lock: seat.pending.clear(); seat.held.clear()
                room.stop.wait(.25); continue
            if seat.exe and room.park: keep_parked(room, seat)
            send_keys(seat)
            image = grab(seat.hwnd)
            if image:
                mark = zlib.crc32(image.tobytes())
                if mark != last:
                    last = mark
                    image.thumbnail((1280, 720))
                    data = io.BytesIO(); image.save(data, 'JPEG', quality=88)
                    jpeg = data.getvalue()
                    seat.publish(jpeg, encoder.encode(jpeg, seat.seq + 1))
        except Exception as exc:
            print(f'Seat {seat.index + 1}:', exc, flush=True); room.stop.wait(.5)
        time.sleep(max(.001, 1 / MAX_FPS - (time.monotonic() - started)))
    if seat.proc: seat.proc.terminate()


def run_audio(room, seat, helper, fixed_pid):
    """Relay one seat's game sound from a process-loopback helper to its listeners,
    starting again whenever the game does."""
    import win32file, win32job, win32pipe
    while not room.stop.is_set():
        pid = fixed_pid or (seat.proc.pid if seat.proc and seat.hwnd and seat.proc.poll() is None else None)
        # Wait for the host copy to be turned down first, so a player never gets a boosted full-volume burst.
        if not pid or (room.gain != 1 and pid not in room.quieted): room.stop.wait(.5); continue
        name = '\\\\.\\pipe\\dumbplay_' + secrets.token_hex(12)
        pipe = win32pipe.CreateNamedPipe(name, win32pipe.PIPE_ACCESS_INBOUND, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT, 1, 65536, 65536, 0, None)
        proc = subprocess.Popen([helper, str(pid), 'includetree', name], creationflags=subprocess.CREATE_NO_WINDOW)
        if room.job: win32job.AssignProcessToJobObject(room.job, int(proc._handle))
        try:
            win32pipe.ConnectNamedPipe(pipe, None)
            header = win32file.ReadFile(pipe, 46)[1]
            if header[:4] != b'RIFF': raise ValueError('Invalid audio header')
            seat.sound = 'f32' if header[20:22] == b'\x03\x00' and header[34:36] == b'\x20\x00' else 's16'
            while not room.stop.is_set():
                data = win32file.ReadFile(pipe, 8192)[1]
                if not data: break
                with seat.lock: listeners = list(seat.listeners)
                for listener in listeners:
                    try: listener.put_nowait(data)
                    except queue.Full:
                        try: listener.get_nowait(); listener.put_nowait(data)
                        except queue.Empty: pass
        except Exception as exc:
            if seat.sound is None: print(f'Seat {seat.index + 1} audio:', exc, flush=True)
        finally:
            seat.sound = None; proc.terminate(); win32file.CloseHandle(pipe)
        room.stop.wait(2)


def host_sessions(room):
    from pycaw.pycaw import AudioUtilities
    pids = {seat.proc.pid for seat in room.seats if seat.proc}
    return [(session.ProcessId, session.SimpleAudioVolume) for session in AudioUtilities.GetAllSessions() if session.ProcessId in pids]


def quiet_host(room):
    """Keep launched games near-silent on the host's speakers. Muting would also silence what
    the players hear, so the games are turned far down and each player's browser turns its own
    copy back up by the same amount."""
    try:
        import comtypes
        import pycaw.pycaw
    except ImportError:
        print('Game sound will play on this PC: install pycaw to keep it off the host speakers.', flush=True); return
    comtypes.CoInitialize()
    room.gain = round(1 / HOST_LEVEL)
    while not room.stop.is_set():
        try:
            for pid, volume in host_sessions(room):
                if volume.GetMasterVolume() > HOST_LEVEL * 2: volume.SetMasterVolume(HOST_LEVEL, None)
                room.quieted.add(pid)
        except Exception as exc: print('Host sound:', exc, flush=True)
        room.stop.wait(.15)
    try:  # Windows remembers per-game volume, so put it back for the next normal launch.
        for _, volume in host_sessions(room): volume.SetMasterVolume(1.0, None)
    except Exception: pass
    room.restored.set()


def make_handler(room):
    base = '/' + room.token
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        disable_nagle_algorithm = True  # headers and body go out as two writes; do not hold the second back

        def handle(self):
            try: super().handle()
            except OSError: pass  # the player closed the page mid-response

        def reply(self, status, body=b'', kind='application/json', extra=()):
            if isinstance(body, (dict, list)): body = json.dumps(body).encode()
            self.send_response(status)
            if body: self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(body))); self.send_header('Cache-Control', 'no-store')
            if status >= 400: self.close_connection = True; self.send_header('Connection', 'close')  # the request body may be unread
            for name, value in extra: self.send_header(name, value)
            self.end_headers(); self.wfile.write(body)

        def route(self):
            parts = urlsplit(self.path)
            path = parts.path.rstrip('/')
            if path != base and not path.startswith(base + '/'): return None, {}
            return path[len(base):], {k: v[0] for k, v in parse_qs(parts.query).items()}

        def body(self, limit=4096):
            if self.headers.get('Content-Type', '').split(';')[0] != 'application/json': self.reply(415); return None
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= limit: raise ValueError()
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict) or not isinstance(data.get('client'), str) or not 8 <= len(data['client']) <= 64: raise ValueError()
                return data
            except (ValueError, TypeError): self.reply(400); return None

        def events(self, events):
            if not isinstance(events, list) or len(events) > 64: raise ValueError()
            return [(str(code), bool(down)) for code, down in events]

        def ws_send(self, opcode, data=b''):
            size = len(data)
            head = bytes([0x80 | opcode]) + (bytes([size]) if size < 126 else b'\x7e' + struct.pack('>H', size) if size < 65536 else b'\x7f' + struct.pack('>Q', size))
            with self.ws_lock: self.wfile.write(head + data)

        def ws_push(self, seat, client, state):
            """Send each new frame as soon as it exists. The number allowed on the way at once
            covers the player's own round trip plus two, so a distant player still gets full
            speed while a slow link skips to the newest frame instead of falling behind."""
            sent = 0
            limit = lambda: WINDOW if state['trip'] == math.inf else min(20, max(WINDOW, math.ceil(state['trip'] * MAX_FPS) + 2))
            try:
                while not room.stop.is_set() and not state['closed']:
                    if seat.owner != client: self.ws_send(8, struct.pack('>H', 4010)); break
                    with state['cond']:
                        if not state['cond'].wait_for(lambda: state['sent'] - state['acked'] < limit() or state['closed'], 2): self.ws_send(9); continue
                    seq, frame = seat.wait_frame(sent, 2)
                    if frame:
                        sent = seq
                        with state['cond']: state['sent'] += 1; state['times'].append(time.monotonic())
                        self.ws_send(2, frame)
                    elif not seat.frame: self.ws_send(1, b'{"ready":false}')
                    else: self.ws_send(9)  # nothing moved on screen; check the player is still there
            except OSError: pass
            finally:
                state['closed'] = True
                try: self.connection.shutdown(2)
                except OSError: pass

        def ws_push_v2(self, seat, client, state):
            last_status = 0
            try:
                while not room.stop.is_set() and not state['closed']:
                    if seat.owner != client: self.ws_send(8, struct.pack('>H', 4010)); break
                    with state['cond']:
                        picture = seat.picture
                        data = state['flow'].prepare(picture) if state['flow'].ready(picture) else None
                    if data: self.ws_send(2, data)
                    now = time.monotonic()
                    if now - last_status > .5:
                        self.ws_send(1, json.dumps({'state': {'seq': seat.seq, 'ready': bool(picture)}}).encode())
                        last_status = now
                    with state['cond']: state['cond'].wait(.004)
            except OSError: pass
            finally:
                state['closed'] = True
                try: self.connection.shutdown(2)
                except OSError: pass

        def websocket(self, seat, client, version=1):
            """One connection per player: frames go out, keys and frame receipts come in."""
            key = self.headers.get('Sec-WebSocket-Key', '')
            if self.headers.get('Upgrade', '').lower() != 'websocket' or not key: self.reply(400); return
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.close_connection = True
            self.send_response(101); self.send_header('Upgrade', 'websocket'); self.send_header('Connection', 'Upgrade'); self.send_header('Sec-WebSocket-Accept', accept); self.end_headers()
            self.connection.settimeout(SEAT_TIMEOUT)
            self.ws_lock = threading.Lock()
            state = {'sent': 0, 'acked': 0, 'closed': False, 'cond': threading.Condition(), 'times': [], 'trip': math.inf}
            if version == 2: state['flow'] = Flow()
            threading.Thread(target=self.ws_push_v2 if version == 2 else self.ws_push, args=(seat, client, state), daemon=True).start()
            try:
                while not state['closed']:
                    first, second = self.rfile.read(2)
                    size = second & 0x7f
                    if not first & 0x80 or not second & 0x80 or size > 125 and (size := struct.unpack('>H', self.rfile.read(2))[0] if size == 126 else 1 << 62) > 4096: break
                    mask = self.rfile.read(4); data = self.rfile.read(size)
                    if len(data) != size: break
                    data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
                    opcode = first & 0x0f
                    if opcode == 8 or seat.owner != client: break
                    seat.seen = time.monotonic()
                    if opcode == 9: self.ws_send(10, data)
                    if opcode != 1: continue
                    message = json.loads(data)
                    if not isinstance(message, dict): break
                    if 'a' in message:
                        with state['cond']:
                            if version == 2: state['flow'].receipt(message['a'])
                            elif state['times']: state['acked'] += 1; state['trip'] = min(state['trip'], time.monotonic() - state['times'].pop(0))
                            state['cond'].notify_all()
                    if version == 2 and message.get('resync'):
                        with state['cond']:
                            if message.get('tiles') is False: state['flow'].tiles = False
                            state['flow'].reset(); state['cond'].notify_all()
                    if 'e' in message: room.press(seat, self.events(message['e']))
                    if 'p' in message: self.ws_send(1, json.dumps({'p': float(message['p'])}).encode())
            except (OSError, ValueError, TypeError, OverflowError): pass
            finally:
                state['closed'] = True
                with state['cond']: state['cond'].notify_all()

        def do_GET(self):
            path, query = self.route()
            if path is None: self.reply(404); return
            if path == '': path = '/index.html'
            if path == '/catalog' and room.catalog is not None:
                self.reply(200, catalog_info(room.catalog))
                return
            if path == '/ws':
                try: seat = room.owned(int(query.get('seat', '')) - 1, query.get('client'))
                except ValueError: seat = None
                if not seat: self.reply(410); return
                seat.seen = time.monotonic()
                self.websocket(seat, query.get('client'), 2 if query.get('v') == '2' else 1); return
            if path == '/frame':
                try: seat = room.owned(int(query.get('seat', '')) - 1, query.get('client'))
                except ValueError: seat = None
                if not seat: self.reply(410); return
                seat.seen = time.monotonic()
                try: after = int(query.get('after', '0'))
                except ValueError: after = 0
                seq, frame = seat.wait_frame(after, 2)
                if frame: self.reply(200, frame, 'image/jpeg', [('X-Seq', str(seq))])
                else: self.reply(204, extra=[('X-Ready', '1' if seat.frame else '0')])
                return
            if path == '/audio':
                try: seat = room.owned(int(query.get('seat', '')) - 1, query.get('client'))
                except ValueError: seat = None
                if not seat or not seat.sound: self.reply(404); return
                listener = queue.Queue(maxsize=40)
                with seat.lock: seat.listeners.add(listener)
                opus = query.get('codec') == 'opus'
                if opus:
                    from realtime import OpusEncoder
                    encoder = OpusEncoder()
                self.close_connection = True
                self.send_response(200); self.send_header('Content-Type', 'application/octet-stream'); self.send_header('X-Audio', 'opus;1' if opus else f'{seat.sound};{room.gain}')
                self.send_header('Cache-Control', 'no-store'); self.send_header('Connection', 'close'); self.end_headers()
                try:
                    while not room.stop.is_set() and seat.sound and seat.owner == query.get('client'):
                        try:
                            data = listener.get(timeout=2)
                            if opus:
                                for timestamp, encoded in encoder.encode(data, seat.sound, room.gain):
                                    self.wfile.write(struct.pack('>IQ', len(encoded), timestamp) + encoded)
                            else: self.wfile.write(data)
                            self.wfile.flush()
                        except queue.Empty: pass  # the game is silent right now
                except OSError: pass
                finally:
                    with seat.lock: seat.listeners.discard(listener)
                return
            if path == '/seats': self.reply(200, room.summary()); return
            target = (WEB / path[1:]).resolve()
            if WEB in target.parents and target.is_file() and target.suffix in TYPES:
                self.reply(200, target.read_bytes(), TYPES[target.suffix], [] if target.suffix == '.html' else [('Cache-Control', 'max-age=3600')])
            else: self.reply(404)

        def do_POST(self):
            path, _ = self.route()
            if path not in ('/join', '/leave', '/input', '/offer'): self.reply(404); return
            data = self.body(65536 if path == '/offer' else 4096)
            if data is None: return
            if path == '/offer':
                try: seat = room.owned(int(data.get('seat')) - 1, data['client'])
                except (ValueError, TypeError, OverflowError): self.reply(400); return
                if not seat: self.reply(410); return
                if not room.realtime: self.reply(503); return
                if not isinstance(data.get('sdp'), str) or len(data['sdp']) > 60000 or data.get('type') != 'offer': self.reply(400); return
                seat.seen = time.monotonic()
                try: answer = room.realtime.offer(seat, data['client'], data['sdp'])
                except (ValueError, TimeoutError): self.reply(503); return
                self.reply(200, answer)
            elif path == '/join':
                want = data.get('want')
                seat = room.join(data['client'], want if isinstance(want, int) else None)
                if not seat: self.reply(409, {'seats': room.summary()}); return
                self.reply(200, {'seat': seat.index + 1, 'game': room.game, 'seats': room.summary(), 'keys': sorted(VK), 'audio': room.audio,
                                 'stream': {'version': 2, 'rtc': bool(room.realtime), 'ice': room.realtime.ice_servers if room.realtime else []}})
            elif path == '/leave':
                room.leave(data['client']); self.reply(204)
            else:
                try:
                    seat = room.owned(int(data.get('seat')) - 1, data['client'])
                    events = self.events(data.get('events'))
                except (ValueError, TypeError, OverflowError): self.reply(400); return
                if not seat: self.reply(410); return
                room.press(seat, events); self.reply(204)

        def log_message(self, *args): pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description='Share game windows with friends on localhost')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--title', help='Exact title of an open window to share as a single seat')
    mode.add_argument('--exe', help='Game to launch once per seat, in the background')
    mode.add_argument('--check-catalog', metavar='PATH', type=Path, help='Validate a local game catalog and print availability as JSON')
    parser.add_argument('--catalog', metavar='PATH', type=Path, help='Expose a local game catalog to players with the room link')
    parser.add_argument('--seats', type=int, default=1, help='How many copies of --exe to run (1-8)')
    parser.add_argument('--game', help='Control profile: a bundled name such as "disaster", or a path to a JSON profile')
    parser.add_argument('--with', dest='companion', help='Extra program to run alongside the room, such as a game server')
    parser.add_argument('--visible', action='store_true', help='Leave launched windows on the desktop instead of hiding them')
    parser.add_argument('--host-sound', action='store_true', help='Let launched games play on this PC\'s speakers too')
    parser.add_argument('--audio-helper', help='Path to a compatible process-loopback capture executable')
    parser.add_argument('--pid', type=int, help='Process ID for audio when sharing with --title')
    parser.add_argument('--port', type=int, default=18765)
    parser.add_argument('--no-webrtc', action='store_true', help='Use adaptive WebSocket pictures instead of direct WebRTC')
    parser.add_argument('--token-file', help='Private local file for keeping the same invitation URL across restarts')
    args = parser.parse_args()
    if args.check_catalog is not None and args.catalog is not None:
        parser.error('Use --check-catalog to inspect a catalog, or --catalog to serve it with a room')
    catalog_file = args.check_catalog or args.catalog
    try:
        catalog = load_catalog(catalog_file) if catalog_file is not None else None
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.check_catalog is not None:
        print(json.dumps(catalog_info(catalog), indent=2))
        return
    if bool(args.title) == bool(args.exe): parser.error('Use either --title or --exe')
    if not 1 <= args.seats <= 8 or (args.title and args.seats != 1): parser.error('--seats must be 1-8, and needs --exe')
    if args.title and bool(args.audio_helper) != bool(args.pid): parser.error('With --title, --audio-helper and --pid must be used together')
    if args.exe and args.pid: parser.error('--pid only applies to --title')
    game = load_game(args.game) if args.game else None
    seats = [Seat(0, title=args.title)] if args.title else [Seat(i, exe=str(Path(args.exe).resolve())) for i in range(args.seats)]
    try: token = room_token(args.token_file)
    except (OSError, ValueError) as exc: parser.error(str(exc))
    room = Room(token, seats, game, park=not args.visible, audio=bool(args.audio_helper), catalog=catalog)
    if not args.no_webrtc:
        try:
            from realtime import Engine
            ice = json.loads(os.environ.get('DUMBPLAY_ICE_SERVERS', '[{"urls":"stun:stun.l.google.com:19302"}]'))
            room.realtime = Engine(room, ice)
        except ImportError:
            print('WebRTC unavailable: install requirements.txt. Using adaptive WebSocket.', flush=True)
    room.job = make_job()
    if args.exe:
        import win32gui
        room.front = win32gui.GetForegroundWindow()
    companion = start(room, str(Path(args.companion).resolve()), None if args.visible else 0) if args.companion else None
    quiet = bool(args.exe) and not args.host_sound
    if quiet: threading.Thread(target=quiet_host, args=(room,), daemon=True).start()
    for seat in seats:
        threading.Thread(target=run_seat, args=(room, seat), daemon=True).start()
        if args.audio_helper: threading.Thread(target=run_audio, args=(room, seat, args.audio_helper, args.pid), daemon=True).start()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(room))
    print(f'Open http://127.0.0.1:{args.port}/{room.token}', flush=True)
    print(f'{len(seats)} seat(s). Anyone with the link can take a seat and send controls. Ctrl+C to stop.', flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        room.stop.set(); server.server_close()
        if room.realtime: room.realtime.close()
        if quiet: room.restored.wait(2)
        for seat in seats:
            if seat.proc: seat.proc.terminate()
        if companion: companion.terminate()


if __name__ == '__main__': main()
