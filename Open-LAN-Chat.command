#!/bin/sh
# Finder does not necessarily inherit the user's shell PATH.
set -eu
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:$PATH"
export PYTHONUTF8=1
for python in python3 python3.14 python3.13 python3.12 python3.11 python3.10; do
    if command -v "$python" >/dev/null 2>&1 && "$python" -c 'import sqlite3,sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
        exec "$python" -B "$PWD/scripts/chat.py" web --open
    fi
done
printf '%s\n' '未找到带 SQLite 的 Python 3.10 或更高版本，请安装后再打开聊天室。' >&2
exit 1
