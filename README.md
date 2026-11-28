# DumbPlay

![DumbPlay animated overview](docs/assets/hero.gif)
[Still image](docs/assets/hero.png)

Give friends one link and let them play games running on your computer from a browser. Each seat has its own game screen, controls and sound. The games run in the background while you keep using the host.

## Start

Install Python 3.12 or newer on Windows, then run `python -m pip install -r requirements.txt`.

**A room where everyone gets their own copy of a game:**

```
python server.py --exe "C:\Games\Game\game.exe" --seats 4
```

DumbPlay starts one copy per seat and keeps them off your desktop, taskbar and Alt+Tab list, without taking focus from what you are doing. It needs no virtual machine. The game must allow several copies to run at once.

**One window you already have open:**

```
python server.py --title "Exact window title"
```

Open the printed local link. To share it across the internet, supply your own authenticated HTTPS tunnel and append the printed token path to that tunnel's URL. Everyone uses the same link; each browser is given the next free seat and keeps it if the page reloads. Stop the room with Ctrl+C, which also closes the games it started.

Anyone with the link can watch a seat and send it controls. Share it only with trusted people. DumbPlay binds to localhost and does not create a tunnel or account for you. The link changes on restart unless `--token-file` is supplied. Keep that file private, outside the repository; remove it while the host is stopped to rotate the invitation.

### Options

| Option | What it does |
| --- | --- |
| `--seats N` | Player seats in a catalog or `--exe` room, from 1 to 8. |
| `--game NAME` | Control guide shown to players: a bundled name such as `disaster`, or a path to your own JSON profile. |
| `--catalog PATH` | Offer the game library in the room. With `--exe` or `--title`, publish availability and keep the fixed game. |
| `--with PATH` | Extra program to run with the room, such as the game's own server. |
| `--audio-helper PATH` | Stream each seat's game sound to its player (see Sound). |
| `--visible` | Leave launched windows on the desktop. |
| `--host-sound` | Let launched games play on your own speakers too. |
| `--no-webrtc` | Use the adaptive WebSocket relay instead of trying a direct connection. |
| `--low-latency` | Try H.264 video and fall back to adaptive JPEG pictures. |
| `--token-file PATH` | Create or reuse a private invitation file so the URL survives restarts. |
| `--linux-host` | Start a Linux catalog room with a private display per seat. |
| `--linux-gpu` | Render Linux seats with headless Weston and Xwayland. Requires `--linux-host`. |

### Check a local game catalog

Keep a JSON catalog on the host outside the repository. Each game needs an `id` of up to 64 lowercase letters, digits or hyphens, starting with a letter or digit, a display `name`, and an absolute `executable` path. An optional absolute `working_directory` defaults to the executable's folder. For game-specific controls, set `profile` to a bundled profile name or a JSON path relative to the catalog.

```json
{
  "games": [
    {"id": "my-game", "name": "My Game", "executable": "C:/Games/My Game/game.exe"}
  ]
}
```

Run `python server.py --check-catalog PATH` to validate the file and see each game's ID, name and availability. This check looks for files and folders without launching a game.

Run `python server.py --catalog PATH --seats 2` to let each player pick and switch their own game. A reload keeps the current game. A seat closes its game after 20 seconds without a player heartbeat. Save before switching. Seats have separate game processes, and each game controls where its saves are stored. Use `--audio-helper` to stream game audio to the browser.

For a fixed-game room, use `--exe` or `--title`. Adding `--catalog PATH` to either mode lets invited players see availability at `/catalog`.

### Linux catalog room

Install Xvfb, xauth, xdotool and the Python dependencies. For audio, also install FFmpeg with PulseAudio support and run the room in a user session with PulseAudio or PipeWire's PulseAudio service.

```
python server.py --linux-host --catalog PATH --seats 1 --token-file PRIVATE_PATH --no-webrtc --low-latency
```

Each Linux seat launches its selected game on a private display and uses a separate audio sink when available. Start with one seat and measure playback before adding more. Point catalog entries at Linux executables or host-managed launchers. A launcher can use the one-based `DUMBPLAY_SEAT` environment variable to select a separate Wine prefix or other save directory for each seat. Games receive browser keyboard events, including the keys mapped from a controller. Use a sandboxed launcher when the game also needs filesystem isolation.

For GPU rendering, add `--linux-gpu` and install Weston and Xwayland. Weston runs headlessly using the host graphics driver.

### Sonic.exe: The Disaster 2D Remake

Install the game with its launcher, then point the room at the game and its bundled server:

```
python server.py --game disaster --seats 4 --exe "PATH\game\Sonicexe The Disaster 2D Remake.exe" --with "PATH\server\BetterServer.exe"
```

Players choose Join Game and press Enter on `localhost` to meet in the same lobby. Each player should pick a different nickname under Options.

## Controls

The page has a Controls menu with three choices, and shows what every button does for the one selected:

- **Keyboard**: keys are held and released exactly as pressed, and letters and numbers work for typing in the game.
- **Controller**: any gamepad the browser supports; it connects when a button is pressed.
- **Touch buttons**: an arrow pad and action buttons under the picture, for phones and tablets.

A game profile names the game's actions and maps them to keys and controller buttons. See [`games/disaster.json`](games/disaster.json) for the format. Without a profile, players get arrows, Enter and Escape, plus letters, numbers and common keys.

## Sound

Launched games are turned down to near silence on your speakers so they do not interrupt you. To let players hear their own game, pass `--audio-helper PATH` with a process-loopback helper that you build separately. DumbPlay runs it as `PATH PROCESS_ID includetree PIPE` and expects a 44.1 kHz stereo WAV stream on that named pipe, as 32-bit float or 16-bit PCM. Use 32-bit float so the near-silent host signal stays clean. The server restores the player's volume before encoding Opus at 96 kbps. With `--title`, also pass `--pid PROCESS_ID`. The helper is not bundled.

### Connections and slower internet

The page first tries WebRTC, with separate channels for controls and pictures and an Opus audio track. If direct connectivity fails, it switches to WebSocket automatically. The status shows **Direct** or **Relay**. The page/signalling URL still needs an HTTPS tunnel; WebRTC media takes a separate network route and is not carried through the tunnel. No webcam or microphone permission is requested.

Each player's JPEG stream starts with a 2 Mbps budget and adapts up to 6 Mbps. When round trips grow, the host reduces the send rate and selects newer pictures to keep delay down. On Linux, JPEG pictures are capped at 640×360 with quality 74. On Windows, they are capped at 1280×720 with quality 88. With `--low-latency`, the H.264 relay uses adaptive bitrate and a 640×360 preset for Linux seats.

In JPEG mode, small changes are sent as lossless regions of the decoded picture. Each update includes all regions changed since the last painted receipt. The browser commits complete updates at once and requests a full picture when a chunk is missing, a region is invalid, or decoding stalls. Full JPEGs are also sent when patches would be larger.

For networks that require TURN, set `DUMBPLAY_ICE_SERVERS` to a JSON array of browser-compatible ICE server objects before starting the host. The default uses Google's public STUN server and no paid relay. Without a reachable direct path or configured TURN server, WebSocket remains available. Credentials in this setting are sent only to players holding the room link; use scoped, short-lived TURN credentials.

## Limitations

DumbPlay is an early prototype. Controls reach the game as keyboard events. Some games ignore background keys, and some windows, including fullscreen-exclusive games, may fail to capture. Concurrent copies can share saves and settings unless their launchers configure separate storage. Capture runs at up to 60 frames per second. The delivered rate depends on capture cost, changes on screen and the player's connection. WebRTC supports JPEG updates and can use H.264 when low-latency video is available. WebSocket audio uses Opus where WebCodecs supports it and otherwise uses PCM. Console browsers and TV casting are outside the tested setup.

![DumbPlay control flow](docs/assets/flow.gif)
[Still image](docs/assets/flow.png)

See [development](docs/DEVELOPMENT.md), [roadmap](docs/ROADMAP.md), [hosting plan](docs/HOSTING_PLAN.md), and [contributing](CONTRIBUTING.md).

Licensed under [MIT](LICENSE). Third-party assets and dependencies retain their own licenses; see [notices](NOTICE.md).
