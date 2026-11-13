import base64
import http.client
import json
import os
import socket
import struct
import threading
import tempfile
from pathlib import Path
import unittest
from http.server import ThreadingHTTPServer
import server

JSON = {"Content-Type": "application/json"}


class RoomTest(unittest.TestCase):
    def setUp(self):
        self.room = server.Room("secret", [server.Seat(0, title="a"), server.Seat(1, title="b")])
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.room))
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True); self.thread.start()

    def tearDown(self):
        self.room.stop.set(); self.http.shutdown(); self.http.server_close(); self.thread.join()

    def request(self, method, path, body=None, headers=JSON):
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        c.request(method, path, json.dumps(body) if body is not None else None, headers if body is not None else {})
        r = c.getresponse(); data = r.read(); c.close(); return r.status, data, r.headers

    def join(self, client): return self.request("POST", "/secret/join", {"client": client})

    def test_page_and_files_need_the_token(self):
        self.assertEqual(self.request("GET", "/wrong")[0], 404)
        self.assertEqual(self.request("GET", "/secretive")[0], 404)
        self.assertIn(b"DumbPlay", self.request("GET", "/secret")[1])
        self.assertEqual(self.request("GET", "/secret/fonts/IBMPlexMono.ttf")[0], 200)
        self.assertEqual(self.request("GET", "/secret/../server.py")[0], 404)
        self.assertEqual(self.request("GET", "/secret/%2e%2e/server.py")[0], 404)

    def test_each_browser_gets_its_own_seat(self):
        first = json.loads(self.join("browser-one")[1])
        self.assertEqual((first["seat"], first["game"]["name"]), (1, "Shared window"))
        self.assertEqual(json.loads(self.join("browser-two")[1])["seat"], 2)
        self.assertEqual(json.loads(self.join("browser-one")[1])["seat"], 1)
        self.assertEqual(self.join("browser-three")[0], 409)
        self.assertEqual(self.request("POST", "/secret/leave", {"client": "browser-one"})[0], 204)
        self.assertEqual(json.loads(self.join("browser-three")[1])["seat"], 1)

    def socket(self, client, seat=1):
        s = socket.create_connection(("127.0.0.1", self.http.server_port), timeout=5)
        s.sendall(f"GET /secret/ws?seat={seat}&client={client} HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {base64.b64encode(os.urandom(16)).decode()}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head: head += s.recv(1)
        return s, int(head.split()[1])

    def say(self, s, message, opcode=1):
        data, mask = json.dumps(message).encode(), os.urandom(4)
        s.sendall(bytes([0x80 | opcode, 0x80 | len(data)]) + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(data)))

    def hear(self, s):
        """Next frame that is not a keep-alive ping, as (opcode, payload)."""
        while True:
            first, size = s.recv(2)
            if size == 126: size = struct.unpack(">H", s.recv(2))[0]
            data = b""
            while len(data) < size: data += s.recv(size - len(data))
            if first & 0x0f != 9: return first & 0x0f, data

    def test_socket_pushes_frames_and_takes_keys(self):
        self.join("browser-one"); self.join("browser-two")
        s, status = self.socket("browser-two"); s.close()
        self.assertEqual(status, 410)
        seat = self.room.seats[0]; seat.publish(b"frame-1")
        s, status = self.socket("browser-one")
        self.assertEqual((status, self.hear(s)), (101, (2, b"frame-1")))
        for n in range(2, 2 + server.WINDOW + 2): seat.publish(b"frame-%d" % n); threading.Event().wait(.05)
        got = [self.hear(s)[1] for _ in range(server.WINDOW - 1)]
        self.assertEqual(got, [b"frame-2", b"frame-3"][:server.WINDOW - 1])
        self.say(s, {"p": 5}); self.assertEqual(self.hear(s), (1, b'{"p": 5.0}'))  # nothing more arrives until receipts do
        self.say(s, {"a": 1}); self.assertEqual(self.hear(s)[1], b"frame-%d" % (server.WINDOW + 3))  # then the newest, not the backlog
        self.say(s, {"e": [["KeyZ", True], ["F4", True]]}); self.say(s, {"p": 6}); self.hear(s)
        self.assertEqual(seat.held, {"KeyZ"})
        self.room.leave("browser-one")
        self.assertEqual(self.hear(s), (8, struct.pack(">H", 4010))); s.close()

    def test_reloading_browser_can_ask_for_its_old_seat(self):
        self.join("browser-one"); self.join("browser-two")
        self.request("POST", "/secret/leave", {"client": "browser-one"}); self.request("POST", "/secret/leave", {"client": "browser-two"})
        self.assertEqual(json.loads(self.request("POST", "/secret/join", {"client": "browser-two", "want": 2})[1])["seat"], 2)
        self.assertEqual(json.loads(self.request("POST", "/secret/join", {"client": "browser-nine", "want": 2})[1])["seat"], 1)

    def test_rejected_requests_cannot_smuggle_a_second_request(self):
        inner = json.dumps({"client": "browser-evil"})
        smuggled = f"POST /secret/join HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {len(inner)}\r\n\r\n{inner}"
        status, _, headers = self.request("POST", "/nope", None, {})
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)
        c.request("POST", "/nope", smuggled, {"Content-Type": "text/plain"}); r = c.getresponse(); r.read()
        self.assertEqual((r.status, r.getheader("Connection")), (404, "close")); c.close()
        self.assertFalse(any(seat.owner for seat in self.room.seats))
        self.assertEqual(self.request("POST", "/secret/input", {"client": "browser-one", "seat": float("inf"), "events": []})[0], 400)

    def test_idle_seat_is_freed_and_keys_released(self):
        seat = self.room.join("browser-one", now=100)
        self.room.press(seat, [("KeyZ", True)])
        self.room.sweep(now=100 + server.SEAT_TIMEOUT + 1)
        self.assertIsNone(seat.owner)
        self.assertIs(self.room.join("browser-two", now=100 + server.SEAT_TIMEOUT + 1), seat)
        self.assertEqual(seat.pending, [("KeyZ", True), ("KeyZ", False)])
        self.assertEqual(seat.held, set())

    def test_input_reaches_only_the_owners_seat(self):
        self.join("browser-one"); self.join("browser-two")
        send = lambda client, seat, events: self.request("POST", "/secret/input", {"client": client, "seat": seat, "events": events})[0]
        self.assertEqual(send("browser-one", 1, [["KeyZ", True], ["KeyZ", True], ["F4", True], ["ArrowLeft", True], ["KeyZ", False]]), 204)
        self.assertEqual(self.room.seats[0].pending, [("KeyZ", True), ("ArrowLeft", True), ("KeyZ", False)])
        self.assertEqual(self.room.seats[0].held, {"ArrowLeft"})
        self.assertEqual(send("browser-two", 1, [["KeyZ", True]]), 410)
        self.assertEqual(self.room.seats[1].pending, [])
        self.assertEqual(send("browser-one", 1, "nope"), 400)
        self.assertEqual(self.request("POST", "/secret/input", {"client": "browser-one"}, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("POST", "/secret/input", {"client": "x"})[0], 400)

    def test_frames_are_private_and_wait_for_changes(self):
        self.join("browser-one")
        self.assertEqual(self.request("GET", "/secret/frame?seat=1&client=browser-two")[0], 410)
        self.room.seats[0].publish(b"jpeg-one")
        status, data, headers = self.request("GET", "/secret/frame?seat=1&client=browser-one&after=0")
        self.assertEqual((status, data, headers["X-Seq"]), (200, b"jpeg-one", "1"))
        threading.Timer(.2, self.room.seats[0].publish, [b"jpeg-two"]).start()
        self.assertEqual(self.request("GET", "/secret/frame?seat=1&client=browser-one&after=1")[1], b"jpeg-two")
        self.assertEqual(json.loads(self.request("GET", "/secret/seats")[1])[0], {"seat": 1, "taken": True, "ready": True})

    def test_bundled_profiles_load(self):
        game = server.load_game("disaster")
        self.assertTrue(all(action["key"] in server.VK for action in game["actions"]))

    def test_optional_token_file_preserves_only_a_valid_invitation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'runtime' / 'invitation'
            first = server.room_token(path)
            self.assertGreaterEqual(len(first), 32)
            self.assertEqual(server.room_token(path), first)
            path.write_text('bad/invitation')
            with self.assertRaises(ValueError): server.room_token(path)


if __name__ == "__main__": unittest.main()
