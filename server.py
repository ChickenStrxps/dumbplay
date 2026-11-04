"""Local, token-protected window viewer. Windows host required for capture."""
import argparse
import io
import queue
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
KEYS = {'up': 0x26, 'down': 0x28, 'left': 0x25, 'right': 0x27, 'select': 0x0D, 'back': 0x1B}

class State:
    def __init__(self, title, token):
        self.title, self.token = title, token
        self.frame = b''
        self.controls = queue.Queue(maxsize=30)
        self.subscribers = set()
        self.lock = threading.Lock()
        self.stop = threading.Event()

def capture(state):
    import ctypes
    import win32con, win32gui, win32ui
    from PIL import Image
    while not state.stop.is_set():
        hwnd = win32gui.FindWindow(None, state.title)
        if hwnd:
            while True:
                try: key = state.controls.get_nowait()
                except queue.Empty: break
                vk = KEYS[key]
                win32gui.PostMessage(hwnd, win32con.WM_KEYDOWN, vk, 1)
                time.sleep(.04)
                win32gui.PostMessage(hwnd, win32con.WM_KEYUP, vk, 0xC0000001)
            src = dc = mem = bitmap = None
            try:
                l,t,r,b = win32gui.GetWindowRect(hwnd)
                if r <= l or b <= t: raise ValueError('Window has no drawable size')
                src = win32gui.GetWindowDC(hwnd)
                dc = win32ui.CreateDCFromHandle(src)
                mem = dc.CreateCompatibleDC()
                bitmap = win32ui.CreateBitmap()
                bitmap.CreateCompatibleBitmap(dc, r-l, b-t)
                mem.SelectObject(bitmap)
                if ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 2):
                    image = Image.frombuffer('RGB', (r-l,b-t), bitmap.GetBitmapBits(True), 'raw', 'BGRX', 0, 1)
                    image.thumbnail((1280,720))
                    data = io.BytesIO(); image.save(data, 'JPEG', quality=85)
                    state.frame = data.getvalue()
            except Exception as exc:
                print('Capture:', exc, flush=True)
            finally:
                if bitmap: win32gui.DeleteObject(bitmap.GetHandle())
                if mem: mem.DeleteDC()
                if dc: dc.DeleteDC()
                if src: win32gui.ReleaseDC(hwnd, src)
        else:
            state.frame = b''
            while not state.controls.empty():
                try: state.controls.get_nowait()
                except queue.Empty: break
        state.stop.wait(.15)

def audio_capture(state, helper, pid):
    import win32pipe, win32file
    name = r"\\.\pipe\dumbplay_" + secrets.token_hex(12)
    pipe = win32pipe.CreateNamedPipe(name, win32pipe.PIPE_ACCESS_INBOUND, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT, 1, 65536, 65536, 0, None)
    proc = subprocess.Popen([helper, str(pid), 'includetree', name], creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        win32pipe.ConnectNamedPipe(pipe, None)
        if win32file.ReadFile(pipe, 46)[1][:4] != b'RIFF': raise ValueError('Invalid audio header')
        print('Game audio connected', flush=True)
        while not state.stop.is_set():
            data = win32file.ReadFile(pipe, 8192)[1]
            if not data: break
            with state.lock:
                for q in list(state.subscribers):
                    try: q.put_nowait(data)
                    except queue.Full:
                        try: q.get_nowait(); q.put_nowait(data)
                        except queue.Empty: pass
    except Exception as exc: print('Audio:', exc, flush=True)
    finally:
        proc.terminate()
        win32file.CloseHandle(pipe)

def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            route = '/' + state.token
            if path.rstrip('/') == route:
                data = (ROOT/'web'/'index.html').read_bytes()
                self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(data))); self.send_header('Cache-Control','no-store'); self.end_headers(); self.wfile.write(data); return
            if path == route+'/audio':
                q = queue.Queue(maxsize=40)
                with state.lock: state.subscribers.add(q)
                self.send_response(200); self.send_header('Content-Type','application/octet-stream'); self.send_header('Cache-Control','no-store'); self.end_headers()
                try:
                    while not state.stop.is_set(): self.wfile.write(q.get(timeout=10)); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, queue.Empty): pass
                finally:
                    with state.lock: state.subscribers.discard(q)
                return
            if path == route+'/stream':
                self.send_response(200); self.send_header('Content-Type','multipart/x-mixed-replace; boundary=frame'); self.send_header('Cache-Control','no-store'); self.end_headers()
                try:
                    while not state.stop.is_set():
                        frame = state.frame
                        if frame:
                            self.wfile.write(b'--frame\r\nContent-Type: image/jpeg\r\nContent-Length: '+str(len(frame)).encode()+b'\r\n\r\n'+frame+b'\r\n'); self.wfile.flush()
                        state.stop.wait(.2)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError): pass
                return
            self.send_error(404)
        def do_POST(self):
            if urlsplit(self.path).path != '/'+state.token+'/control': self.send_error(404); return
            if self.headers.get('Content-Type','').split(';')[0] != 'application/json': self.send_error(415); return
            import json
            try:
                n = int(self.headers.get('Content-Length','0'))
                if not 0 < n <= 64: raise ValueError()
                key = json.loads(self.rfile.read(n)).get('key')
                if key not in KEYS: raise ValueError()
            except (ValueError, TypeError, AttributeError): self.send_error(400); return
            try: state.controls.put_nowait(key)
            except queue.Full: self.send_error(429); return
            self.send_response(204); self.end_headers()
        def log_message(self, *args): pass
    return Handler

def main():
    parser=argparse.ArgumentParser(description='Share a Windows window on localhost')
    parser.add_argument('--title',required=True,help='Exact window title')
    parser.add_argument('--port',type=int,default=18765)
    parser.add_argument('--audio-helper', help='Path to a compatible process-loopback capture executable')
    parser.add_argument('--pid',type=int,help='Target process ID for audio')
    args=parser.parse_args()
    if bool(args.audio_helper) != bool(args.pid): parser.error('--audio-helper and --pid must be used together')
    state=State(args.title,secrets.token_urlsafe(24))
    threading.Thread(target=capture,args=(state,),daemon=True).start()
    if args.audio_helper: threading.Thread(target=audio_capture,args=(state,args.audio_helper,args.pid),daemon=True).start()
    server=ThreadingHTTPServer(('127.0.0.1',args.port),make_handler(state))
    print(f'Open http://127.0.0.1:{args.port}/{state.token}',flush=True)
    print('Anyone with the link can send controls. Ctrl+C to stop.',flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: state.stop.set(); server.server_close()
if __name__=='__main__': main()
