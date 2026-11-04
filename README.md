# DumbPlay

![DumbPlay animated overview](docs/assets/hero.gif)
[Still image](docs/assets/hero.png)

Share a Windows game window with friends in a browser, with touch controls and a connected browser gamepad. DumbPlay is an early prototype: it sends a small set of keyboard navigation keys to the selected window.

## Start

On Windows, install Python, then run `python -m pip install -r requirements.txt` and `python server.py --title "Exact window title"`. Open the printed local link. To share it across the internet, supply your own authenticated HTTPS tunnel and append the printed token path to that tunnel's URL. Stop the server with Ctrl+C.

Anyone with the link can see the window and send controls. Share it only with trusted people. It binds to localhost, and does not create a tunnel or account for you. The link changes on restart.

## Controls and limitations

Use the on-screen arrows, Select and Back, or connect a browser-supported gamepad and press a button to activate it. The D-pad and left stick map to arrows; A and B map to Enter and Escape. This is keyboard emulation, not a virtual Xbox controller. Many games ignore window messages, some windows cannot be captured, and fullscreen exclusive games may fail. The window must be open on the normal Windows desktop. Game audio requires a separately built, compatible process-loopback helper: pass `--audio-helper PATH --pid PROCESS_ID`. The helper must stream 44.1 kHz stereo PCM WAV to the named pipe supplied as its third argument. Audio capture and TV casting are not bundled. Frame-rate and latency suit menus and casual games, not fast action.

![DumbPlay control flow](docs/assets/flow.gif)
[Still image](docs/assets/flow.png)

See [development](docs/DEVELOPMENT.md), [roadmap](docs/ROADMAP.md), [hosting plan](docs/HOSTING_PLAN.md), and [contributing](CONTRIBUTING.md).

Licensed under [MIT](LICENSE). Third-party assets and dependencies retain their own licenses; see [notices](NOTICE.md).
