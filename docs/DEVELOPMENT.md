# Development

Run `bash tools/ci_checks.sh`. To regenerate artwork, install Pillow 12.1.1 and run `python tools/cards/make_cards.py`. Inspect frames 0, 15, 30 and 45 before committing.

Install requirements first. Developer-only browser checks additionally need `pip install playwright` and an installed Edge browser. Run `python tools/stream_smoke.py PATH_OUTSIDE_REPO`. The smoke test launches headless Edge with audio output muted and disposable synthetic rooms; it does not launch games or touch the desktop. It compares a fixed pre-change baseline with the current code, tests WebRTC and forced WebSocket/Opus, injects missing/reordered chunks and corrupt/stalled decoders, closes the direct transport to test fallback, and runs a byte-throttled TCP proxy. Output includes screenshots, a real recovery GIF and JSON results. Unit tests compare cumulative patch output against decoded full JPEGs, including delayed acknowledgments, reverts and randomized losses.
