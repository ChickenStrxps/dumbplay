import base64
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from http.server import ThreadingHTTPServer
from linux_host import X11Host
import server

JSON = {"Content-Type": "application/json"}


class CatalogTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.catalog = self.root / "catalog.json"
        self.executable = self.root / "Game One.exe"
        self.executable.touch()
        self.entry = {"id": "game-one", "name": "Game One", "executable": str(self.executable)}

    def write(self, entries):
        self.catalog.write_text(json.dumps({"games": entries}), encoding="utf-8")

    def test_catalog_check_only_reports_player_metadata(self):
        self.write([
            self.entry,
            {"id": "missing-exe", "name": "Missing Game", "executable": str(self.root / "not installed.exe")},
            dict(self.entry, id="missing-dir", working_directory=str(self.root / "missing directory")),
        ])
        result = subprocess.run(
            [sys.executable, str(server.ROOT / "server.py"), "--check-catalog", str(self.catalog)],
            capture_output=True, text=True, check=True, timeout=10,
        )
        self.assertEqual(json.loads(result.stdout), {"games": [
            {"id": "game-one", "name": "Game One", "available": True},
            {"id": "missing-exe", "name": "Missing Game", "available": False},
            {"id": "missing-dir", "name": "Game One", "available": False},
        ]})
        self.assertEqual(result.stderr, "")

    def test_catalog_preserves_host_only_working_directory(self):
        configured = self.root / "working"
        configured.mkdir()
        self.write([self.entry, dict(self.entry, id="custom", working_directory=str(configured))])
        games = server.load_catalog(self.catalog)
        self.assertEqual(games["game-one"].working_directory, self.root)
        self.assertEqual(games["custom"].working_directory, configured)
        self.assertTrue(games["custom"].player_info()["available"])

    def test_catalog_keeps_host_only_launch_arguments(self):
        self.write([dict(self.entry, arguments=["-screen-width", "960"]), dict(self.entry, id="plain")])
        games = server.load_catalog(self.catalog)
        self.assertEqual(games["game-one"].arguments, ("-screen-width", "960"))
        self.assertEqual(games["plain"].arguments, ())
        self.assertNotIn("arguments", games["game-one"].player_info())
        for bad in ("-screen-width 960", [960]):
            self.write([dict(self.entry, arguments=bad)])
            with self.assertRaisesRegex(ValueError, "arguments must be a list of strings"):
                server.load_catalog(self.catalog)

    def test_catalog_resolves_a_profile_relative_to_the_catalog(self):
        (self.root / 'controls.json').write_text(json.dumps(server.DEFAULT_GAME), encoding='utf-8')
        self.write([dict(self.entry, profile='controls.json')])
        self.assertEqual(server.load_catalog(self.catalog)['game-one'].profile, server.DEFAULT_GAME)

    def test_catalog_rejects_invalid_metadata_and_paths(self):
        for entries, reason in (
            ([self.entry, self.entry], 'duplicates id "game-one"'),
            ([dict(self.entry, id="Game One")], "id must start"),
            ([dict(self.entry, name=" ")], "name must be a non-empty string"),
            ([dict(self.entry, executable="relative.exe")], "executable must be an absolute path"),
            ([dict(self.entry, working_directory=None)], "working_directory must be an absolute path"),
            ([dict(self.entry, shell="anything")], "optional working_directory"),
        ):
            with self.subTest(reason=reason):
                self.write(entries)
                with self.assertRaisesRegex(ValueError, reason):
                    server.load_catalog(self.catalog)


class SessionCleanupTest(unittest.TestCase):
    def test_failed_linux_teardown_blocks_replacement_and_preserves_other_seat(self):
        fixture = Path(__file__).resolve()
        games = {name: server.CatalogGame(name, name.title(), fixture, fixture.parent)
                 for name in ('red', 'green', 'blue')}
        first, second = server.Seat(0), server.Seat(1)
        room = server.Room('secret', [first, second], catalog=games, picker=True)
        for seat, name, client in ((first, 'red', 'browser-one'), (second, 'blue', 'browser-two')):
            seat.host = X11Host(seat=seat.index + 1)
            seat.host.command = Mock()
            seat.host.launch = Mock(side_effect=lambda game: Mock())
            room.join(client)
            self.assertEqual(room.select(seat, client, 0, name)[0], 202)
            server.sync_selection(room, seat)
            seat.phase, seat.hwnd = 'playing', 'fixture-window'
        previous, unaffected = first.proc, second.proc
        room.press(first, [('KeyZ', True)], 'browser-one', 1)
        room.press(second, [('KeyX', True)], 'browser-two', 1)
        first.host.command.assert_not_called()
        second.host.command.assert_not_called()
        first.host.send_keys(first)
        second.host.send_keys(second)
        first.host.command.side_effect = subprocess.TimeoutExpired('xdotool', 1)
        room.press(first, [('KeyZ', False)], 'browser-one', 1)
        with self.assertRaises(subprocess.TimeoutExpired):
            first.host.send_keys(first)
        self.assertEqual(first.host.pressed, {'z'})
        self.assertEqual(first.pending, [('KeyZ', False)])
        previous.close.side_effect = [OSError('fixture close failure'), None]

        self.assertEqual(room.select(first, 'browser-one', 1, 'green')[0], 202)
        server.sync_selection(room, first)
        self.assertIs(first.proc, previous)
        self.assertEqual(first.phase, 'failed')
        self.assertFalse(server.check_session(room, first, 0))
        self.assertEqual(first.host.pressed, {'z'})
        first.host.launch.assert_called_once_with(games['red'])

        self.assertEqual(room.select(first, 'browser-one', 2, 'green')[0], 202)
        server.sync_selection(room, first)
        self.assertIsNone(first.proc)
        self.assertEqual(first.phase, 'failed')
        self.assertEqual(first.host.pressed, {'z'})
        first.host.launch.assert_called_once_with(games['red'])
        self.assertEqual(previous.close.call_count, 2)

        second.publish(b'blue frame')
        first.host.command.side_effect = None
        self.assertEqual(room.select(first, 'browser-one', 3, 'green')[0], 202)
        server.sync_selection(room, first)
        first.host.command.assert_called_with('xdotool', 'keyup', '--delay', '0', 'z',
                                              check=True, timeout=1)
        first.host.launch.assert_called_with(games['green'])
        self.assertFalse(first.host.pressed)
        self.assertEqual(first.phase, 'starting')
        self.assertIs(second.proc, unaffected)
        unaffected.close.assert_not_called()
        self.assertEqual((second.phase, second.held, second.host.pressed, second.frame),
                         ('playing', {'KeyX'}, {'x'}, b'blue frame'))

    def test_linux_key_commands_use_the_requested_timeout(self):
        seat = server.Seat(0)
        host = seat.host = X11Host()
        seat.hwnd = 'fixture-window'
        seat.pending = [('KeyZ', True)]
        with patch('linux_host.subprocess.run') as command:
            host.send_keys(seat)
            command.assert_called_once_with(('xdotool', 'keydown', '--delay', '0', 'z'),
                                            env=host.env, check=True, timeout=1)
            self.assertEqual(host.pressed, {'z'})
            host.release_keys()
            command.assert_called_with(('xdotool', 'keyup', '--delay', '0', 'z'),
                                       env=host.env, check=True, timeout=1)
            self.assertFalse(host.pressed)

    def test_linux_launcher_exit_keeps_the_live_group(self):
        seat = server.Seat(0)
        seat.host = X11Host()
        room = server.Room('secret', [seat], picker=True)
        seat.phase = 'playing'
        process = seat.proc = Mock()
        process.poll.return_value = 0
        process.group_running.side_effect = [True, False]
        self.assertTrue(server.check_session(room, seat, 0))
        self.assertIs(seat.proc, process)
        self.assertTrue(server.check_session(room, seat, .1))
        self.assertFalse(server.check_session(room, seat, .5))
        self.assertIsNone(seat.proc)
        process.close.assert_called_once()

    def test_departed_seat_retries_cleanup_without_another_guest(self):
        seat = server.Seat(0)
        room = server.Room('secret', [seat], picker=True)
        room.join('browser-one')
        process = seat.proc = Mock()
        process.close.side_effect = [OSError('fixture close failure'), None]
        room.leave('browser-one')
        with patch('server.time.monotonic', return_value=10) as clock:
            self.assertTrue(server.sync_selection(room, seat))
            self.assertFalse(server.sync_selection(room, seat))
            self.assertIs(seat.proc, process)
            clock.return_value = 11
            self.assertTrue(server.sync_selection(room, seat))
        self.assertIsNone(seat.owner)
        self.assertIsNone(seat.proc)
        self.assertEqual(seat.phase, 'idle')
        self.assertEqual(process.close.call_count, 2)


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

    def test_catalog_endpoint_requires_opt_in_and_the_room_token(self):
        self.assertEqual(self.request("GET", "/secret/catalog")[0], 404)
        with tempfile.TemporaryDirectory() as folder:
            working_directory = Path(folder).resolve()
            executable = working_directory / "Private install.exe"
            self.room.catalog = {"game-one": server.CatalogGame("game-one", "Game One", executable, working_directory)}
            self.assertEqual(self.request("GET", "/wrong/catalog")[0], 404)
            status, data, headers = self.request("GET", "/secret/catalog")
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(data), {"games": [{"id": "game-one", "name": "Game One", "available": False}]})
            executable.touch()
            self.assertTrue(json.loads(self.request("GET", "/secret/catalog")[1])["games"][0]["available"])

    def test_each_browser_gets_its_own_seat(self):
        first = json.loads(self.join("browser-one")[1])
        self.assertEqual((first["seat"], first["game"]["name"]), (1, "Shared window"))
        self.assertEqual(json.loads(self.join("browser-two")[1])["seat"], 2)
        self.assertEqual(json.loads(self.join("browser-one")[1])["seat"], 1)
        self.assertEqual(self.join("browser-three")[0], 409)
        self.assertEqual(self.request("POST", "/secret/leave", {"client": "browser-one"})[0], 204)
        self.assertEqual(json.loads(self.join("browser-three")[1])["seat"], 1)

    def test_linux_audio_is_advertised_for_the_seat_with_a_monitor(self):
        first, second = self.room.seats
        first.host = X11Host(seat=1)
        second.host = X11Host(seat=2)
        second.host.monitor = 'seat2.monitor'
        self.assertFalse(json.loads(self.join('browser-one')[1])['audio'])
        self.assertTrue(json.loads(self.join('browser-two')[1])['audio'])

    def test_picker_retries_reconnects_and_fences_old_input_and_frames(self):
        fixture = Path(__file__).resolve()
        self.room.picker = True
        self.room.catalog = {name: server.CatalogGame(name, name.title(), fixture, fixture.parent)
                             for name in ('red', 'blue', 'broken')}
        first, second = self.room.seats
        one, two = 'browser-one', 'browser-two'

        def select(client, seat, generation, game_id):
            status, body, _ = self.request('POST', '/secret/select', {
                'client': client, 'seat': seat, 'generation': generation, 'id': game_id,
            })
            return status, json.loads(body) if body else None

        def playing(seat):
            server.sync_selection(self.room, seat)
            seat.phase = 'playing'
            seat.publish(b'frame')
            return seat.proc

        with patch.object(server, 'SessionProcess') as launch:
            launch.side_effect = lambda game, park: Mock()
            self.assertEqual(json.loads(self.join(one)[1])['session']['phase'], 'idle')
            self.join(two)
            self.assertEqual(select(two, 1, 0, 'red')[0], 410)
            self.assertEqual(select(one, 1, 0, 'missing')[0], 422)
            self.assertEqual(select(one, 1, 0, 'red')[0], 202)
            self.assertEqual(select(two, 2, 0, 'blue')[0], 202)
            previous, unaffected = playing(first), playing(second)
            self.room.press(first, [('KeyZ', True)], one, 1)
            self.room.press(second, [('KeyX', True)], two, 1)
            self.assertEqual(select(one, 1, 1, 'blue')[0], 202)
            self.assertEqual(select(one, 1, 1, 'blue')[0], 200)
            self.assertEqual(select(one, 1, 1, 'red')[0], 409)
            self.assertEqual(json.loads(self.join(one)[1])['session']['generation'], 2)
            self.assertEqual(self.request('GET', '/secret/frame?seat=1&client=browser-one&generation=1')[0], 410)
            self.assertEqual(self.request('POST', '/secret/input', {
                'seat': 1, 'client': one, 'generation': 1, 'events': [['KeyZ', True]],
            })[0], 410)
            playing(first)
            previous.close.assert_called_once()
            self.assertEqual(launch.call_count, 3)
            self.assertIs(second.proc, unaffected)
            self.assertEqual((first.held, second.held), (set(), {'KeyX'}))
            launch.side_effect = OSError('fixture launch failure')
            self.assertEqual(select(one, 1, 2, 'broken')[0], 202)
            server.sync_selection(self.room, first)
            status, failed = select(one, 1, 2, 'broken')
            self.assertEqual((status, failed['phase']), (200, 'failed'))
            self.assertTrue(failed['error'])
            self.assertIsNone(first.proc)
            self.assertEqual(launch.call_count, 4)
            self.assertEqual(select(one, 1, 3, 'broken')[0], 202)
            self.room.leave(two)
            server.sync_selection(self.room, second)
            unaffected.close.assert_called_once()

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
