"""Local, token-protected game room. Each player gets a seat: one background
window, streamed to their browser and driven by their own controls."""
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
import signal
import struct
import subprocess
import sys
import threading
import time
import zlib
from dataclasses import dataclass
from contextlib import ExitStack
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
START_TIMEOUT = 30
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
    if not isinstance(game, dict) or not isinstance(game.get('name'), str) or not isinstance(game.get('actions'), list):
        raise ValueError('Game profile needs a name and actions')
    for action in game['actions']:
        if not isinstance(action, dict) or not isinstance(action.get('key'), str) or action['key'] not in VK:
            raise ValueError(f'Unsupported action in profile: {action}')
    return game


@dataclass(frozen=True)
class CatalogGame:
    id: str
    name: str
    executable: Path
    working_directory: Path
    profile: dict | None = None
    arguments: tuple = ()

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
        if not isinstance(entry, dict) or set(entry) - {'id', 'name', 'executable', 'working_directory', 'profile', 'arguments'}:
            raise ValueError(f'{label} must contain id, name, executable, optional working_directory, profile and arguments')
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
        profile = None
        if 'profile' in entry:
            value = entry['profile']
            if not isinstance(value, str) or not value or '\0' in value:
                raise ValueError(f'{label} profile must be a bundled name or JSON path')
            if Path(value).suffix:
                value = str(Path(path).parent / value)
            profile = load_game(value)
        arguments = entry.get('arguments', [])
        if not isinstance(arguments, list) or not all(isinstance(a, str) and '\0' not in a for a in arguments):
            raise ValueError(f'{label} arguments must be a list of strings')
        games[game_id] = CatalogGame(game_id, name.strip(), executable, working_directory, profile, tuple(arguments))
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
        self.host = None
        self.index, self.title, self.exe = index, title, exe
        self.hwnd = self.proc = None
        self.frame, self.seq = b'', 0
        self.picture = None
        self.raw, self.raw_seq = None, 0
        self.picture_wanted = 0.0  # last time a viewer used JPEG pictures rather than H.264
        self.cond = threading.Condition()
        self.owner, self.seen = None, 0.0
        self.held = set()
        self.pending = []
        self.listeners = set()
        self.sound = None  # 'f32' or 's16' once the audio helper is connected
        self.started = 0.0
        self.next_group_check = 0.0
        self.lock = threading.Lock()
        self.keys = threading.Lock()  # keeps key messages in order across threads
        self.generation = 0
        self.running_generation = 0
        self.cleanup_retry_at = 0
        self.selection = None
        self.phase = 'idle'
        self.error = None

    def select(self, game):
        """Invalidate the old stream and inputs immediately. Called with the seat locked."""
        self.generation += 1
        self.phase = ('switching' if self.proc else 'starting') if game else 'idle'
        self.selection, self.error, self.hwnd, self.sound = game, None, None, None
        self.pending.clear()
        self.held.clear()
        self.listeners.clear()
        self.publish(b'')

    def publish(self, frame, picture=None):
        with self.cond:
            self.frame = frame; self.picture = picture; self.seq += 1; self.cond.notify_all()
        if not frame: self.raw = None

    def publish_raw(self, image, captured):
        self.raw_seq += 1
        self.raw = self.raw_seq, captured, image

    def wait_frame(self, after, timeout):
        with self.cond:
            self.cond.wait_for(lambda: self.seq != after and self.frame, timeout)
            return (self.seq, self.frame) if self.seq != after else (after, b'')


class Room:
    def __init__(self, token, seats, game=None, park=True, audio=False, *, catalog=None, picker=False):
        if game is None and (picker or any(seat.exe for seat in seats)):
            game = dict(DEFAULT_GAME, name='Game room', tip='')
        self.token, self.seats, self.game, self.park, self.audio = token, seats, game or DEFAULT_GAME, park, audio
        self.catalog = catalog
        self.picker = picker
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.restored = threading.Event()
        self.job = self.front = None
        self.gain = 1
        self.quieted = set()  # process IDs confirmed quiet on the host's speakers
        self.volume_lock = threading.Lock()
        self.original_volumes = {}
        self.realtime = None
        self.video = False
        self.host = None

    def sweep(self, now=None):
        """Free seats whose player has gone quiet, letting go of any keys they held."""
        now = time.monotonic() if now is None else now
        with self.lock:
            for seat in self.seats:
                if seat.owner and now - seat.seen > SEAT_TIMEOUT: self._release(seat, now)

    def join(self, client, want=None, now=None):
        """Give this browser its seat back, else the one it asks for, else the first free one. None when full."""
        now = time.monotonic() if now is None else now
        self.sweep(now)
        with self.lock:
            free = [s for s in self.seats if not s.owner]
            seat = next((s for s in self.seats if s.owner == client), None) or next((s for s in free if s.index + 1 == want), None) or next(iter(free), None)
            if seat:
                with seat.lock:
                    seat.owner, seat.seen = client, now
            return seat

    def leave(self, client):
        with self.lock:
            for seat in self.seats:
                if seat.owner == client: self._release(seat)

    def _release(self, seat, now=None):
        with seat.lock:
            if now is not None and now - seat.seen <= SEAT_TIMEOUT: return
            seat.owner = None
            if self.picker:
                seat.select(None)
            else:
                seat.pending.extend((code, False) for code in sorted(seat.held)); seat.held.clear()
        if self.realtime: self.realtime.drop(seat)

    def owned(self, index, client):
        if not 0 <= index < len(self.seats): return None
        seat = self.seats[index]
        return seat if client and seat.owner == client else None

    def matches(self, seat, client, generation):
        return seat.owner == client and (not self.picker or seat.generation == generation)

    def touch(self, seat, client, generation):
        with seat.lock:
            if not self.matches(seat, client, generation): return False
            seat.seen = time.monotonic()
            return True

    def session(self, seat):
        """Return the public snapshot while holding the seat lock."""
        game = seat.selection
        profile = dict(game.profile or self.game, name=game.name) if game else None
        return {'generation': seat.generation, 'id': game.id if game else None, 'phase': seat.phase,
                'error': seat.error, 'game': profile}

    def has_audio(self, seat):
        return bool(seat.host.monitor) if seat.host else self.audio

    def select(self, seat, client, generation, game_id):
        with seat.lock:
            if seat.owner != client: return 410, b''
            seat.seen = time.monotonic()
            current = self.session(seat)
            if generation != seat.generation:
                # A retried request returns its current result without starting a second copy.
                return (200 if current['id'] == game_id else 409), current
            if current['id'] == game_id and seat.phase != 'failed': return 200, current
            game = self.catalog.get(game_id)
            if not game or not game.player_info()['available']:
                return 422, {'error': 'This game is unavailable. Ask the host to check its installation.'}
            seat.select(game)
            return 202, self.session(seat)

    def press(self, seat, events, client=None, generation=None):
        """Queue key changes, dropping repeats and unknown keys."""
        with seat.lock:
            if client is not None and not self.matches(seat, client, generation): return False
            if self.picker and seat.phase != 'playing': return True
            for code, down in events:
                if code not in VK or len(seat.pending) > 200: continue
                if bool(down) == (code in seat.held): continue
                (seat.held.add if down else seat.held.discard)(code)
                seat.pending.append((code, bool(down)))
        # The Linux capture worker owns xdotool so it cannot block the WebRTC loop.
        if seat.hwnd and not seat.host: send_keys(seat)
        return True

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


def spawn_in_job(job, executable, args, cwd, show=None, flags=0):
    """Attach the process before any code can start descendants."""
    import win32job, win32process
    info = win32process.STARTUPINFO()
    if show is not None:
        info.dwFlags, info.wShowWindow = subprocess.STARTF_USESHOWWINDOW, show
    command = subprocess.list2cmdline([executable, *args])
    process, thread, pid, _ = win32process.CreateProcess(
        executable, command, None, None, False, flags | win32process.CREATE_SUSPENDED, None, cwd, info)
    try:
        win32job.AssignProcessToJobObject(job, process)
        win32process.ResumeThread(thread)
    except Exception:
        try:
            win32process.TerminateProcess(process, 1)
        finally:
            process.Close()
        raise
    finally:
        thread.Close()
    return process, pid


class SessionProcess:
    def __init__(self, game, park):
        self.job = make_job()
        try:
            self.handle, self.pid = spawn_in_job(self.job, str(game.executable), list(game.arguments), str(game.working_directory),
                                                 7 if park else None, subprocess.CREATE_NO_WINDOW if park else 0)
        except Exception:
            self.job.Close()
            raise

    def poll(self):
        import win32event, win32process
        if win32event.WaitForSingleObject(self.handle, 0) == win32event.WAIT_OBJECT_0:
            return win32process.GetExitCodeProcess(self.handle)
        return None

    def close(self):
        import win32job
        deadline = time.monotonic() + 3
        terminated = False
        while self.group_running():
            if not terminated:
                win32job.TerminateJobObject(self.job, 1)
                terminated = True
            if time.monotonic() >= deadline: raise TimeoutError('Game processes did not exit')
            time.sleep(.02)
        self.job.Close()
        self.handle.Close()

    def group_running(self):
        import win32job
        info = win32job.QueryInformationJobObject(self.job, win32job.JobObjectBasicAccountingInformation)
        return bool(info['ActiveProcesses'])


def fail_session(seat, generation, error):
    with seat.lock:
        if seat.generation == generation:
            seat.phase, seat.error = 'failed', error
            seat.hwnd = seat.sound = None
            seat.held.clear()
            seat.pending.clear()
            seat.listeners.clear()
            seat.publish(b'')


def close_session(room, seat):
    with seat.keys:
        with seat.lock:
            process = seat.proc
        try:
            if seat.host:
                seat.host.release_keys()
            elif process:
                restore_game_volume(room, process.pid)
        finally:
            if process:
                process.close()
                with seat.lock:
                    seat.proc = None


def sync_selection(room, seat):
    with seat.lock:
        generation, game = seat.generation, seat.selection
        if generation == seat.running_generation:
            if game is not None or seat.phase != 'failed' or time.monotonic() < seat.cleanup_retry_at:
                return False
    seat.running_generation = generation
    try:
        close_session(room, seat)
    except Exception as exc:
        seat.cleanup_retry_at = time.monotonic() + 1
        print(f'Seat {seat.index + 1} cleanup: {exc}', flush=True)
        fail_session(seat, generation, 'The previous game could not shut down. Ask the host to check it.')
        return True
    with seat.lock:
        if seat.generation != generation:
            return True
        if game is None:
            seat.phase, seat.error = 'idle', None
            return True
    if not room.stop.is_set():
        try:
            process = seat.host.launch(game) if seat.host else SessionProcess(game, room.park)
            with seat.lock:
                seat.proc = process
                seat.started = time.monotonic()
                seat.next_group_check = 0.0
                if seat.generation == generation:
                    seat.phase = 'starting'
        except Exception as exc:
            print(f'Seat {seat.index + 1} launch: {exc}', flush=True)
            fail_session(seat, generation, 'Could not launch this game. Check with the host or retry.')
    return True


def check_session(room, seat, now):
    """Report an early exit or a window that never produced a usable frame."""
    if not seat.proc or seat.phase in ('idle', 'failed'): return False
    exit_code = seat.proc.poll()
    if exit_code is not None and seat.host:
        # The launcher can exit before the game. Keep process-table scans off the frame cadence.
        if now >= seat.next_group_check and seat.proc.group_running():
            seat.next_group_check = now + .5
        if now < seat.next_group_check:
            exit_code = None
    timeout = 60 if room.host else START_TIMEOUT
    if exit_code is None and (seat.phase != 'starting' or now - seat.started < timeout): return True
    error = ('Game did not produce video in time. Retry or ask the host to check it.' if exit_code is None
             else f'Game exited (code {exit_code}). Retry or ask the host to check it.')
    fail_session(seat, seat.running_generation, error)
    close_session(room, seat)
    return False


def keep_parked(room, seat, hwnd):
    """Hold a launched game off every monitor, out of the taskbar and Alt+Tab, and hand
    focus back if it grabs it. Games often re-centre themselves while starting, so this
    runs on every pass rather than once."""
    import win32api, win32con, win32gui, win32process
    front = win32gui.GetForegroundWindow()
    if front == hwnd:
        # Windows only lets the foreground thread hand focus on, so borrow the game's input queue to do it.
        target = room.front
        if target and target != hwnd and win32gui.IsWindow(target):
            mine, theirs = win32api.GetCurrentThreadId(), win32process.GetWindowThreadProcessId(hwnd)[0]
            try:
                win32process.AttachThreadInput(mine, theirs, True)
                try: win32gui.SetForegroundWindow(target)
                finally: win32process.AttachThreadInput(mine, theirs, False)
            except Exception: pass
    elif front and win32process.GetWindowThreadProcessId(front)[1] not in {proc.pid for other in room.seats if (proc := other.proc)}: room.front = front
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
        with seat.lock:
            hwnd = seat.hwnd
            if not hwnd: return
            events, seat.pending = seat.pending, []
        for code, down in events:
            vk = VK[code]
            lparam = 1 | ctypes.windll.user32.MapVirtualKeyW(vk, 0) << 16 | (1 << 24 if vk in EXTENDED else 0)
            if not down: lparam |= 0xC0000000
            win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN if down else win32con.WM_KEYUP, vk, lparam)


def run_seat(room, seat):
    """Capture one seat's window and deliver its player's keys until the room stops."""
    if seat.host:
        find = seat.host.window
        capture = seat.host.grab
        deliver = seat.host.send_keys
    else:
        import ctypes
        import win32gui
        ctypes.windll.user32.SetProcessDPIAware()

        def find(seat):
            return seat.hwnd if seat.hwnd and win32gui.IsWindow(seat.hwnd) else find_window(seat)

        capture = grab
        deliver = send_keys
    last = jpeg_mark = None
    last_raw = last_jpeg = 0
    encoder = Encoder()
    while not room.stop.is_set():
        started = time.monotonic()
        try:
            room.sweep()
            if room.picker:
                if sync_selection(room, seat):
                    last = jpeg_mark = None
                    encoder = Encoder()
                if not check_session(room, seat, started): room.stop.wait(.1); continue
            elif seat.exe and (seat.proc is None or seat.proc.poll() is not None):
                seat.hwnd = None
                if started - seat.started < 5: room.stop.wait(.5); continue  # do not spin if the game keeps exiting
                seat.started = started; launch(room, seat)
            hwnd = find(seat) or None
            with seat.lock:
                if room.picker and seat.generation != seat.running_generation: continue
                seat.hwnd = hwnd
                if not hwnd:
                    if seat.frame or seat.raw: seat.publish(b'')
                    seat.pending = []
                    seat.held.clear()
            if not hwnd:
                last = jpeg_mark = None
                room.stop.wait(.25); continue
            if seat.proc and room.park and not room.host: keep_parked(room, seat, hwnd)
            deliver(seat)
            image = capture(hwnd)
            if room.host and seat.phase == 'starting' and image and image.getbbox() is None:
                room.stop.wait(.05)
                continue
            if image:
                image.thumbnail((1280, 720), reducing_gap=2)
                mark = zlib.crc32(image.tobytes())
                raw = room.video and (mark != last or started - last_raw >= .2)
                # With H.264 on, JPEG costs more than capture itself, so only make it at full
                # rate while some viewer is actually on the picture path.
                pictures = not room.video or started - seat.picture_wanted < 3
                jpeg = mark != jpeg_mark and started - last_jpeg >= (0 if not room.video else .048 if pictures else 1)
                if raw:
                    with seat.lock:
                        if room.picker and seat.generation != seat.running_generation: continue
                        if room.picker: seat.phase = 'playing'
                        seat.publish_raw(image, started)
                    last_raw = started
                    last = mark
                if jpeg:
                    picture_image = image
                    if seat.host:
                        picture_image = image.copy()
                        picture_image.thumbnail((640, 360))
                    data = io.BytesIO(); picture_image.save(data, 'JPEG', quality=74 if seat.host else 88)
                    jpeg = data.getvalue()
                    picture = encoder.encode(jpeg, seat.seq + 1)
                    with seat.lock:
                        if room.picker:
                            if seat.generation != seat.running_generation: continue
                            seat.phase = 'playing'
                        seat.publish(jpeg, picture)
                    last_jpeg, jpeg_mark = started, mark
        except Exception as exc:
            print(f'Seat {seat.index + 1}:', exc, flush=True); room.stop.wait(.5)
        time.sleep(max(.001, 1 / MAX_FPS - (time.monotonic() - started)))
    if room.picker:
        close_session(room, seat)
    elif seat.proc:
        seat.proc.terminate()


def run_audio(room, seat, helper, fixed_pid):
    """Relay one seat's game sound from a process-loopback helper to its listeners,
    starting again whenever the game does."""
    import pywintypes, win32event, win32file, win32job, win32pipe, winerror
    while not room.stop.is_set():
        with seat.lock:
            game_process, generation = seat.proc, seat.generation
            pid = fixed_pid or (game_process.pid if game_process and seat.hwnd and game_process.poll() is None else None)
        # Wait for the host copy to be turned down first, so a player never gets a boosted full-volume burst.
        if not pid or (room.gain != 1 and pid not in room.quieted): room.stop.wait(.5); continue
        name = '\\\\.\\pipe\\dumbplay_' + secrets.token_hex(12)
        pipe = win32pipe.CreateNamedPipe(name, win32pipe.PIPE_ACCESS_INBOUND, win32pipe.PIPE_NOWAIT, 1, 65536, 65536, 0, None)
        process = None
        def current():
            return not room.stop.is_set() and seat.generation == generation and seat.proc is game_process

        def running():
            return current() and win32event.WaitForSingleObject(process, 0) == win32event.WAIT_TIMEOUT

        try:
            with seat.lock:
                if not current(): continue
                job = game_process.job if room.picker else room.job
                process, _ = spawn_in_job(job, helper, [str(pid), 'includetree', name], None, flags=subprocess.CREATE_NO_WINDOW)
            while running():
                try:
                    if win32pipe.ConnectNamedPipe(pipe, None) == winerror.ERROR_PIPE_CONNECTED: break
                except pywintypes.error as exc:
                    if exc.winerror != winerror.ERROR_PIPE_LISTENING: raise
                room.stop.wait(.02)
            else:
                continue
            while running() and win32pipe.PeekNamedPipe(pipe, 0)[1] < 46:
                room.stop.wait(.01)
            if not running(): continue
            header = win32file.ReadFile(pipe, 46)[1]
            if header[:4] != b'RIFF': raise ValueError('Invalid audio header')
            kind = 'f32' if header[20:22] == b'\x03\x00' and header[34:36] == b'\x20\x00' else 's16'
            with seat.lock:
                if not current(): continue
                seat.sound = kind
            while running():
                size = min(8192, win32pipe.PeekNamedPipe(pipe, 0)[1])
                size -= size % (8 if kind == 'f32' else 4)
                if not size: room.stop.wait(.01); continue
                data = win32file.ReadFile(pipe, size)[1]
                with seat.lock:
                    if not current(): break
                    listeners = list(seat.listeners)
                for listener in listeners:
                    try: listener.put_nowait(data)
                    except queue.Full:
                        try: listener.get_nowait(); listener.put_nowait(data)
                        except queue.Empty: pass
        except Exception as exc:
            if current() and seat.sound is None: print(f'Seat {seat.index + 1} audio:', exc, flush=True)
        finally:
            with seat.lock:
                if seat.generation == generation: seat.sound = None
            if process is not None:
                try:
                    import win32process
                    if win32event.WaitForSingleObject(process, 0) == win32event.WAIT_TIMEOUT:
                        win32process.TerminateProcess(process, 1)
                except pywintypes.error:
                    pass  # the job may already have closed
                finally:
                    process.Close()
            pipe.Close()
        room.stop.wait(2)


def host_sessions(pids):
    from pycaw.pycaw import AudioUtilities
    return (session for session in AudioUtilities.GetAllSessions() if session.ProcessId in pids)


def restore_game_volume(room, pid):
    with room.volume_lock:
        room.quieted.discard(pid)
        levels = room.original_volumes.pop(pid, None)
        if not levels: return
        import comtypes
        comtypes.CoInitialize()
        try:
            for session in host_sessions({pid}):
                level = levels.get(session.InstanceIdentifier)
                if level is not None:
                    session.SimpleAudioVolume.SetMasterVolume(level, None)
        except Exception as exc:
            print('Restoring host sound:', exc, flush=True)
        finally:
            comtypes.CoUninitialize()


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
            with room.volume_lock:
                pids = {proc.pid for seat in room.seats if (proc := seat.proc)}
                for session in host_sessions(pids) if pids else ():
                    pid, volume = session.ProcessId, session.SimpleAudioVolume
                    level = volume.GetMasterVolume()
                    room.original_volumes.setdefault(pid, {}).setdefault(session.InstanceIdentifier, level)
                    if level > HOST_LEVEL * 2: volume.SetMasterVolume(HOST_LEVEL, None)
                    room.quieted.add(pid)
        except Exception as exc: print('Host sound:', exc, flush=True)
        room.stop.wait(.15)
    for pid in list(room.original_volumes):
        restore_game_volume(room, pid)
    comtypes.CoUninitialize()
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

        def ws_push(self, seat, client, generation, state):
            """Send each new frame as soon as it exists. The number allowed on the way at once
            covers the player's own round trip plus two, so a distant player still gets full
            speed while a slow link skips to the newest frame instead of falling behind."""
            sent = 0
            limit = lambda: WINDOW if state['trip'] == math.inf else min(20, max(WINDOW, math.ceil(state['trip'] * MAX_FPS) + 2))
            try:
                while not room.stop.is_set() and not state['closed']:
                    if not room.matches(seat, client, generation): self.ws_send(8, struct.pack('>H', 4010)); break
                    with state['cond']:
                        if not state['cond'].wait_for(lambda: state['sent'] - state['acked'] < limit() or state['closed'], 2): self.ws_send(9); continue
                    seq, frame = seat.wait_frame(sent, 2)
                    if not room.matches(seat, client, generation): self.ws_send(8, struct.pack('>H', 4010)); break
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

        def ws_push_v2(self, seat, client, generation, state):
            last_status = 0
            try:
                while not room.stop.is_set() and not state['closed']:
                    with seat.lock:
                        valid = room.matches(seat, client, generation)
                        picture, seq = seat.picture, seat.seq
                        seat.picture_wanted = time.monotonic()
                    if not valid: self.ws_send(8, struct.pack('>H', 4010)); break
                    with state['cond']:
                        data = state['flow'].prepare(picture) if state['flow'].ready(picture) else None
                    if data: self.ws_send(2, data)
                    now = time.monotonic()
                    if now - last_status > .5:
                        self.ws_send(1, json.dumps({'state': {'seq': seq, 'ready': bool(picture)}}).encode())
                        last_status = now
                    with state['cond']: state['cond'].wait(.004)
            except OSError: pass
            finally:
                state['closed'] = True
                try: self.connection.shutdown(2)
                except OSError: pass

        def ws_push_video(self, seat, client, generation, state):
            video = state['flow']
            last_status = 0
            try:
                while not room.stop.is_set() and not state['closed']:
                    with seat.lock:
                        valid = room.matches(seat, client, generation)
                        frame = seat.raw
                    if not valid: self.ws_send(8, struct.pack('>H', 4010)); break
                    with state['cond']:
                        packets = [video.sent_packet(seq, packet) for seq, packet in video.encode(frame)] if video.ready(frame) else []
                    for data in packets:
                        self.ws_send(2, data)
                    now = time.monotonic()
                    if now - last_status > .5:
                        self.ws_send(1, json.dumps({'state': {'ready': bool(frame)}}).encode())
                        last_status = now
                    # Windows condition waits can round 4 ms up to a system tick.
                    time.sleep(.004)
            except OSError:
                pass
            except Exception as exc:
                print(f'Seat {seat.index + 1} H.264 relay: {exc}', flush=True)
                try: self.ws_send(8, struct.pack('>H', 4012))
                except OSError: pass
            finally:
                state['closed'] = True
                try: self.connection.shutdown(2)
                except OSError: pass

        def websocket(self, seat, client, generation, version=1):
            """One connection per player: frames go out, keys and frame receipts come in."""
            key = self.headers.get('Sec-WebSocket-Key', '')
            if self.headers.get('Upgrade', '').lower() != 'websocket' or not key: self.reply(400); return
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            self.close_connection = True
            self.send_response(101); self.send_header('Upgrade', 'websocket'); self.send_header('Connection', 'Upgrade'); self.send_header('Sec-WebSocket-Accept', accept); self.end_headers()
            self.connection.settimeout(SEAT_TIMEOUT)
            self.ws_lock = threading.Lock()
            state = {'sent': 0, 'acked': 0, 'closed': False, 'cond': threading.Condition(), 'times': [], 'trip': math.inf}
            if version == 3:
                from video import RelayVideo
                state['flow'], push = RelayVideo(constrained=bool(seat.host)), self.ws_push_video
            elif version == 2:
                state['flow'], push = Flow(), self.ws_push_v2
            else:
                push = self.ws_push
            threading.Thread(target=push, args=(seat, client, generation, state), daemon=True).start()
            try:
                while not state['closed']:
                    first, second = self.rfile.read(2)
                    size = second & 0x7f
                    if not first & 0x80 or not second & 0x80 or size > 125 and (size := struct.unpack('>H', self.rfile.read(2))[0] if size == 126 else 1 << 62) > 4096: break
                    mask = self.rfile.read(4); data = self.rfile.read(size)
                    if len(data) != size: break
                    data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
                    opcode = first & 0x0f
                    if opcode == 8 or not room.touch(seat, client, generation): break
                    if opcode == 9: self.ws_send(10, data)
                    if opcode != 1: continue
                    message = json.loads(data)
                    if not isinstance(message, dict): break
                    if 'a' in message:
                        with state['cond']:
                            if version >= 2: state['flow'].receipt(message['a'])
                            elif state['times']: state['acked'] += 1; state['trip'] = min(state['trip'], time.monotonic() - state['times'].pop(0))
                            state['cond'].notify_all()
                    if version >= 2 and message.get('resync'):
                        with state['cond']:
                            if version == 2 and message.get('tiles') is False: state['flow'].tiles = False
                            state['flow'].reset(); state['cond'].notify_all()
                    if 'e' in message: room.press(seat, self.events(message['e']), client, generation)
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
            if path in ('/ws', '/frame', '/audio', '/session'):
                client = query.get('client')
                try:
                    seat = room.owned(int(query.get('seat', '')) - 1, client)
                    generation = int(query['generation']) if 'generation' in query else None
                except ValueError: self.reply(400); return
                if not seat: self.reply(404 if path == '/audio' else 410); return
                if path == '/session':
                    if not room.picker: self.reply(404); return
                    with seat.lock:
                        if seat.owner != client: self.reply(410); return
                        seat.seen = time.monotonic()
                        session = room.session(seat)
                    self.reply(200, session); return
                if not room.touch(seat, client, generation): self.reply(410); return
                if path == '/ws':
                    version = query.get('v')
                    if version == '3' and not room.video: self.reply(404); return
                    self.websocket(seat, client, generation, int(version) if version in ('2', '3') else 1); return
            if path == '/frame':
                try: after = int(query.get('after', '0'))
                except ValueError: after = 0
                seat.picture_wanted = time.monotonic()
                seq, frame = seat.wait_frame(after, 2)
                if not room.matches(seat, client, generation): self.reply(410); return
                if frame: self.reply(200, frame, 'image/jpeg', [('X-Seq', str(seq))])
                else: self.reply(204, extra=[('X-Ready', '1' if seat.frame else '0')])
                return
            if path == '/audio':
                listener = queue.Queue(maxsize=40)
                with seat.lock:
                    kind = seat.sound if room.matches(seat, client, generation) else None
                    if kind: seat.listeners.add(listener)
                if not kind: self.reply(404); return
                opus = query.get('codec') == 'opus'
                if opus:
                    from realtime import OpusEncoder
                    encoder = OpusEncoder()
                self.close_connection = True
                self.send_response(200); self.send_header('Content-Type', 'application/octet-stream'); self.send_header('X-Audio', 'opus;1' if opus else f'{kind};{room.gain}')
                self.send_header('Cache-Control', 'no-store'); self.send_header('Connection', 'close'); self.end_headers()
                try:
                    while not room.stop.is_set() and seat.sound == kind and room.matches(seat, client, generation):
                        try:
                            data = listener.get(timeout=2)
                            if not room.matches(seat, client, generation): break
                            if opus:
                                for timestamp, encoded in encoder.encode(data, kind, room.gain):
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
            if path not in ('/join', '/leave', '/input', '/offer', '/select') or path == '/select' and not room.picker: self.reply(404); return
            data = self.body(65536 if path == '/offer' else 4096)
            if data is None: return
            generation = data.get('generation')
            if generation is not None and type(generation) is not int: self.reply(400); return
            if path == '/offer':
                try: seat = room.owned(int(data.get('seat')) - 1, data['client'])
                except (ValueError, TypeError, OverflowError): self.reply(400); return
                if not seat or not room.touch(seat, data['client'], generation): self.reply(410); return
                if not room.realtime: self.reply(503); return
                if not isinstance(data.get('sdp'), str) or len(data['sdp']) > 60000 or data.get('type') != 'offer': self.reply(400); return
                try: answer = room.realtime.offer(seat, data['client'], data['sdp'], generation)
                except (ValueError, TimeoutError): self.reply(503); return
                self.reply(200, answer)
            elif path == '/join':
                want = data.get('want')
                seat = room.join(data['client'], want if isinstance(want, int) else None)
                if not seat: self.reply(409, {'seats': room.summary()}); return
                result = {'seat': seat.index + 1, 'game': room.game, 'seats': room.summary(), 'keys': sorted(VK), 'audio': room.has_audio(seat),
                          'stream': {'version': 2, 'video': room.video, 'rtc': bool(room.realtime),
                                     'ice': room.realtime.ice_servers if room.realtime else []}}
                if room.picker:
                    with seat.lock: result['session'] = room.session(seat)
                self.reply(200, result)
            elif path == '/leave':
                room.leave(data['client']); self.reply(204)
            elif path == '/select':
                if type(data.get('seat')) is not int or type(generation) is not int or not isinstance(data.get('id'), str):
                    self.reply(400); return
                seat = room.owned(data['seat'] - 1, data['client'])
                if not seat: self.reply(410); return
                status, session = room.select(seat, data['client'], generation, data['id'])
                self.reply(status, session)
            else:
                try:
                    seat = room.owned(int(data.get('seat')) - 1, data['client'])
                    events = self.events(data.get('events'))
                except (ValueError, TypeError, OverflowError): self.reply(400); return
                if not seat or not room.press(seat, events, data['client'], generation): self.reply(410); return
                self.reply(204)

        def log_message(self, *args): pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description='Share game windows with friends on localhost')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--title', help='Exact title of an open window to share as a single seat')
    mode.add_argument('--exe', help='Game to launch once per seat, in the background')
    mode.add_argument('--check-catalog', metavar='PATH', type=Path, help='Validate a local game catalog and print availability as JSON')
    parser.add_argument('--catalog', metavar='PATH', type=Path, help='Choose games from a local catalog, or show availability with --exe or --title')
    parser.add_argument('--seats', type=int, default=1, help='Number of player seats (1-8)')
    parser.add_argument('--game', help='Control profile: a bundled name such as "disaster", or a path to a JSON profile')
    parser.add_argument('--with', dest='companion', help='Extra program to run alongside the room, such as a game server')
    parser.add_argument('--visible', action='store_true', help='Leave launched windows on the desktop instead of hiding them')
    parser.add_argument('--host-sound', action='store_true', help='Let launched games play on this PC\'s speakers too')
    parser.add_argument('--audio-helper', help='Path to a compatible process-loopback capture executable')
    parser.add_argument('--pid', type=int, help='Process ID for audio when sharing with --title')
    parser.add_argument('--port', type=int, default=18765)
    parser.add_argument('--no-webrtc', action='store_true', help='Use adaptive WebSocket pictures instead of direct WebRTC')
    parser.add_argument('--low-latency', action='store_true', help='Use hardware H.264 when available, with adaptive pictures as fallback')
    parser.add_argument('--token-file', help='Private local file for keeping the same invitation URL across restarts')
    parser.add_argument('--linux-host', action='store_true', help='Host catalog seats on private X11 displays on Linux')
    parser.add_argument('--linux-gpu', action='store_true', help='Use headless Weston and Xwayland for Linux game rendering')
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
    if not (args.title or args.exe or args.catalog): parser.error('Use --title, --exe or --catalog')
    picker = bool(args.catalog and not (args.title or args.exe))
    if args.linux_gpu and not args.linux_host:
        parser.error('--linux-gpu requires --linux-host')
    if args.linux_host:
        if sys.platform != 'linux' or not picker:
            parser.error('--linux-host requires a Linux catalog room')
        if args.audio_helper or args.companion or args.visible or args.host_sound:
            parser.error('--linux-host manages its own display and audio')
    elif os.name != 'nt':
        parser.error('Use --linux-host on Linux')
    if not 1 <= args.seats <= 8 or (args.title and args.seats != 1): parser.error('--seats must be 1-8, and --title supports only one seat')
    if args.title and bool(args.audio_helper) != bool(args.pid): parser.error('With --title, --audio-helper and --pid must be used together')
    if not args.title and args.pid: parser.error('--pid only applies to --title')
    game = load_game(args.game) if args.game else None
    executable = str(Path(args.exe).resolve()) if args.exe else None
    seats = [Seat(i, title=args.title, exe=executable) for i in range(args.seats)]
    try: token = room_token(args.token_file)
    except (OSError, ValueError) as exc: parser.error(str(exc))
    room = Room(token, seats, game, park=not args.visible, audio=bool(args.audio_helper), catalog=catalog, picker=picker)
    with ExitStack() as resources:
        if args.linux_host:
            from linux_host import X11Host, capture_authority
            signal.signal(signal.SIGTERM, stop_linux_room)
            signal.signal(signal.SIGINT, stop_linux_room)
            room.host = True
            for seat in seats:
                seat.host = resources.enter_context(X11Host(accelerated=args.linux_gpu, seat=seat.index + 1))
            resources.enter_context(capture_authority([seat.host for seat in seats]))
        serve_room(room, args)


def stop_linux_room(signum, frame):
    # Service managers can signal both the inhibitor and its child.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.default_int_handler(signum, frame)


def serve_room(room, args):
    if args.low_latency:
        try:
            from video import H264
            codec = H264().open()
            room.video = True
            print(f'Low-latency video: {codec}, 848x480, up to 60 fps.', flush=True)
        except Exception as exc:
            print(f'H.264 video unavailable ({exc}). Using adaptive pictures.', flush=True)
    if not args.no_webrtc:
        try:
            from realtime import Engine
            ice = json.loads(os.environ.get('DUMBPLAY_ICE_SERVERS', '[{"urls":"stun:stun.l.google.com:19302"}]'))
            room.realtime = Engine(room, ice)
        except ImportError:
            print('WebRTC unavailable: install requirements.txt. Using adaptive WebSocket.', flush=True)
    if not room.host:
        room.job = make_job()
    if not room.host and (args.exe or room.picker):
        import win32gui
        room.front = win32gui.GetForegroundWindow()
    companion = start(room, str(Path(args.companion).resolve()), None if args.visible else 0) if args.companion else None
    quiet = not room.host and bool(args.exe or room.picker) and not args.host_sound
    if quiet: threading.Thread(target=quiet_host, args=(room,), daemon=True).start()
    server = ThreadingHTTPServer(('127.0.0.1', args.port), make_handler(room))
    workers = []
    for seat in room.seats:
        worker = threading.Thread(target=run_seat, args=(room, seat), daemon=True)
        worker.start()
        workers.append(worker)
        if args.audio_helper: threading.Thread(target=run_audio, args=(room, seat, str(Path(args.audio_helper).resolve()), args.pid), daemon=True).start()
        if seat.host and seat.host.monitor:
            audio = threading.Thread(target=seat.host.audio, args=(room, seat), daemon=True)
            audio.start()
            workers.append(audio)
    address = f'http://127.0.0.1:{args.port}'
    if room.host:
        print(f'Listening at {address}. Use the token file to retrieve the invitation.', flush=True)
    else:
        print(f'Open {address}/{room.token}', flush=True)
    print(f'{len(room.seats)} seat(s). Anyone with the link can take a seat and send controls. Ctrl+C to stop.', flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally:
        room.stop.set(); server.server_close()
        if room.realtime: room.realtime.close()
        if quiet: room.restored.wait(2)
        for worker in workers:
            worker.join(4)
        if companion: companion.terminate()


if __name__ == '__main__': main()
