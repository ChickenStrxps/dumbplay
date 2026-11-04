#!/usr/bin/env bash
set -euo pipefail
python -m py_compile server.py tools/cards/make_cards.py
python -m unittest discover -s tests -v
