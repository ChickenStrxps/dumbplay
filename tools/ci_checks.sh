#!/usr/bin/env bash
set -euo pipefail
python -m py_compile server.py linux_host.py streaming.py realtime.py video.py tools/cards/make_cards.py tools/stream_smoke.py
python -m unittest discover -s tests -v
node --check web/stream.js
