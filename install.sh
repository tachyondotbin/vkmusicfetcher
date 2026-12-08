#!/usr/bin/env sh
set -e
cd "$(dirname "$(readlink -f "$0")")"
python -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
chmod +x vkmusicfetcher
echo "готово: ./vkmusicfetcher login"
