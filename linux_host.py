"""One Linux catalog seat on an authenticated, private X11 display."""
import os
import queue
import secrets
import select
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack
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
            try:
                os.killpg(self.pid, sig)
            except ProcessLookupError:
                break
            try:
                self.wait(timeout)
            except subprocess.TimeoutExpired:
                continue
        self.wait()
        if self.stdout:
            self.stdout.close()


class X11Host:
    def __init__(self, accelerated=False):
        self.resources = ExitStack()
        self.accelerated = accelerated
        self.env = dict(os.environ)
        for key in ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'PULSE_SERVER', 'PULSE_SINK'):
            self.env.pop(key, None)
        self.monitor = None
        self.pressed = set()

    def command(self, *cmd, **kwargs):
        return subprocess.run(cmd, env=self.env, timeout=3, **kwargs)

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
            previous_auth = os.environ.get('XAUTHORITY')
            if previous_auth is None:
                setup.callback(os.environ.pop, 'XAUTHORITY')
            else:
                setup.callback(os.environ.__setitem__, 'XAUTHORITY', previous_auth)
            os.environ['XAUTHORITY'] = str(auth)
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
                events, seat.pending = seat.pending, []
            commands = []
            for code, down in events:
                key = KEYSYMS[code]
                commands.extend(('keydown' if down else 'keyup', '--delay', '0', key))
                if down:
                    self.pressed.add(key)
                else:
                    self.pressed.discard(key)
            self.command('xdotool', *commands, check=True)

    def release_keys(self):
        if self.pressed:
            self.command('xdotool', 'keyup', '--delay', '0', *sorted(self.pressed))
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
