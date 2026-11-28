"""Linux catalog seats on authenticated, private X11 displays."""
import os
import queue
import secrets
import select
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path


KEYSYMS = {
    'ArrowLeft': 'Left', 'ArrowRight': 'Right', 'ArrowUp': 'Up', 'ArrowDown': 'Down',
    'Enter': 'Return', 'Escape': 'Escape', 'Space': 'space', 'Backspace': 'BackSpace',
    'Tab': 'Tab', 'ShiftLeft': 'Shift_L', 'ShiftRight': 'Shift_R', 'ControlLeft': 'Control_L',
    'ControlRight': 'Control_R', 'Period': 'period', 'Comma': 'comma', 'Minus': 'minus',
    'Equal': 'equal', 'Slash': 'slash', 'Semicolon': 'semicolon', 'Quote': 'apostrophe',
    'Delete': 'Delete',
}
KEYSYMS.update({f'Key{letter.upper()}': letter for letter in 'abcdefghijklmnopqrstuvwxyz'})
KEYSYMS.update({f'Digit{digit}': digit for digit in '0123456789'})


class Child(subprocess.Popen):
    def __init__(self, command, **kwargs):
        super().__init__(command, start_new_session=True, **kwargs)

    def close(self):
        # Children such as Wine's server may outlive the initial launcher.
        for sig, timeout in ((signal.SIGTERM, 1), (signal.SIGKILL, 1)):
            if not self.group_running():
                break
            try:
                os.killpg(self.pid, sig)
            except ProcessLookupError:
                break
            deadline = time.monotonic() + timeout
            while self.group_running() and time.monotonic() < deadline:
                time.sleep(.02)
        if self.group_running():
            raise TimeoutError('Game processes did not exit')
        self.wait(timeout=1)
        if self.stdout:
            self.stdout.close()

    def group_running(self):
        if self.poll() is None:
            return True
        try:
            os.killpg(self.pid, 0)
        except ProcessLookupError:
            return False
        # Adopted zombies can still be listed in the group until init reaps them.
        for path in Path('/proc').glob('[0-9]*/stat'):
            try:
                stat = path.read_bytes()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            state, _, group, *_ = stat.rsplit(b')', 1)[1].split()
            if int(group) == self.pid and state != b'Z':
                return True
        return False


@contextmanager
def capture_authority(hosts):
    # Pillow reads XAUTHORITY from the process environment. Each launcher
    # still receives only the credentials for its own display.
    with tempfile.TemporaryDirectory(prefix='dumbplay-capture-') as scratch:
        authority = Path(scratch) / 'authority'
        authority.touch(mode=0o600)
        for host in hosts:
            records = host.command('xauth', 'nlist', host.env['DISPLAY'],
                                   capture_output=True, check=True).stdout
            host.command('xauth', '-f', str(authority), 'nmerge', '-', input=records, check=True)
        previous = os.environ.get('XAUTHORITY')
        os.environ['XAUTHORITY'] = str(authority)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop('XAUTHORITY', None)
            else:
                os.environ['XAUTHORITY'] = previous


class X11Host:
    def __init__(self, accelerated=False, seat=1):
        self.resources = ExitStack()
        self.accelerated = accelerated
        self.env = dict(os.environ)
        for key in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'PULSE_SERVER', 'PULSE_SINK'):
            self.env.pop(key, None)
        self.env['DUMBPLAY_SEAT'] = str(seat)
        self.monitor = None
        self.pressed = set()

    def command(self, *cmd, timeout=3, **kwargs):
        return subprocess.run(cmd, env=self.env, timeout=timeout, **kwargs)

    def __enter__(self):
        with self.resources as setup:
            scratch = Path(setup.enter_context(tempfile.TemporaryDirectory(prefix='dumbplay-')))
            auth = scratch / 'authority'
            auth.touch(mode=0o600)
            self.env['XAUTHORITY'] = str(auth)
            cookie = secrets.token_hex(16)
            self.authorize(':0', cookie)
            display_env = self.env
            if self.accelerated:
                display_env = self.start_compositor(scratch, setup)
                command = ['Xwayland', '-geometry', '960x540']
            else:
                command = ['Xvfb', '-screen', '0', '960x540x24']
            read, write = os.pipe()
            with os.fdopen(read, 'r', encoding='ascii') as ready:
                try:
                    command += ['-displayfd', str(write), '-nolisten', 'tcp', '-auth', str(auth), '-noreset']
                    display = Child(command, pass_fds=(write,), env=display_env)
                    setup.callback(display.close)
                finally:
                    os.close(write)
                number = ready.readline().strip() if select.select([ready], [], [], 5)[0] else ''
            if not number.isdecimal():
                raise RuntimeError('The private X11 display did not start')
            self.env['DISPLAY'] = ':' + number
            self.authorize(self.env['DISPLAY'], cookie)
            self.setup_audio(setup)
            self.resources = setup.pop_all()
        return self

    def start_compositor(self, scratch, setup):
        env = dict(self.env, XDG_RUNTIME_DIR=str(scratch), WAYLAND_DISPLAY='dumbplay')
        command = ['weston', '--backend=headless', '--renderer=gl', '--shell=kiosk', '--no-config',
                   '--idle-time=0', '--socket=dumbplay', '--fake-seat', '--width=960', '--height=540']
        compositor = Child(command, env=env)
        setup.callback(compositor.close)
        for _ in range(50):
            if compositor.poll() is not None:
                break
            if (scratch / 'dumbplay').is_socket():
                return env
            time.sleep(.1)
        raise RuntimeError('Weston did not start a private compositor')

    def authorize(self, display, cookie):
        self.command('xauth', 'source', '-', input=f'add {display} . {cookie}\n',
                     text=True, check=True)

    def setup_audio(self, setup):
        if not shutil.which('ffmpeg', path=self.env.get('PATH')):
            return
        sink = 'dumbplay_' + secrets.token_hex(6)
        try:
            result = self.command('pactl', 'load-module', 'module-null-sink',
                                  f'sink_name={sink}', 'rate=48000', 'channels=2',
                                  text=True, capture_output=True, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f'Game audio unavailable: {exc}', flush=True)
            return
        module = result.stdout.strip()
        setup.callback(self.command, 'pactl', 'unload-module', module)
        self.env['PULSE_SINK'] = sink
        self.monitor = sink + '.monitor'

    def __exit__(self, *exc):
        self.resources.close()

    def launch(self, game):
        return Child([str(game.executable), *game.arguments], cwd=game.working_directory,
                     env=self.env, stdin=subprocess.DEVNULL)

    def window(self, seat):
        if seat.hwnd:
            return seat.hwnd
        result = self.command('xdotool', 'search', '--onlyvisible', '--name', '.',
                              text=True, capture_output=True)
        if not result.stdout.strip():
            return None
        window = result.stdout.splitlines()[-1]
        focused = self.command('xdotool', 'mousemove', '0', '0', 'windowfocus', window,
                               stderr=subprocess.DEVNULL)
        if focused.returncode:
            return None
        return window

    def grab(self, hwnd):
        from PIL import ImageGrab

        return ImageGrab.grab(xdisplay=self.env['DISPLAY'])

    def send_keys(self, seat):
        with seat.keys:
            with seat.lock:
                if not seat.hwnd or not seat.pending:
                    return
                pending = seat.pending
                events = pending[:]
            commands = []
            pressed = self.pressed.copy()
            for code, down in events:
                key = KEYSYMS[code]
                commands.extend(('keydown' if down else 'keyup', '--delay', '0', key))
                if down:
                    pressed.add(key)
                    # A failed xdotool batch may already have pressed this key.
                    self.pressed.add(key)
                else:
                    pressed.discard(key)
            self.command('xdotool', *commands, check=True, timeout=1)
            self.pressed = pressed
            with seat.lock:
                del pending[:len(events)]

    def release_keys(self):
        if self.pressed:
            self.command('xdotool', 'keyup', '--delay', '0', *sorted(self.pressed), check=True, timeout=1)
            self.pressed.clear()

    def audio(self, room, seat):
        while not room.stop.is_set():
            try:
                audio = Child(['ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'pulse',
                               '-i', self.monitor, '-ac', '2', '-ar', '44100', '-f', 's16le', 'pipe:1'],
                              stdout=subprocess.PIPE, env=self.env)
            except OSError as exc:
                print(f'Game audio unavailable: {exc}', flush=True)
                return
            try:
                while not room.stop.is_set():
                    if not select.select([audio.stdout], [], [], .2)[0]:
                        continue
                    data = audio.stdout.read1(3528)
                    if not data:
                        break
                    with seat.lock:
                        if seat.phase != 'playing':
                            continue
                        seat.sound = 's16'
                        listeners = list(seat.listeners)
                    for listener in listeners:
                        try:
                            listener.put_nowait(data)
                        except queue.Full:
                            try:
                                listener.get_nowait()
                                listener.put_nowait(data)
                            except (queue.Empty, queue.Full):
                                pass
            finally:
                audio.close()
                with seat.lock:
                    seat.sound = None
            room.stop.wait(2)
