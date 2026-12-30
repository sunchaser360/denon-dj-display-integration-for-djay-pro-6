#!/bin/bash
# Denon DJ Display Integration for djay Pro 6. Sets everything up on first use.
# Author: jenztag
cd "$(dirname "$0")" || exit 1
BASE="$HOME/Library/Application Support/denon-djay-display"
OLD="$HOME/Library/Application Support/sclive4-djay"   # name in earlier versions
if [ -d "$OLD" ] && [ ! -e "$BASE" ]; then mv "$OLD" "$BASE"; fi
PY="$BASE/venv/bin/python"

if ! "$PY" -c "import usb, libusb_package, PIL, numpy" >/dev/null 2>&1; then
    echo "First start: setting everything up. This takes a minute or two ..."
    if ! python3 -c "import venv" >/dev/null 2>&1; then
        echo
        echo "Python 3 is missing. If a window offered to install the developer"
        echo "tools, confirm it and start again afterwards."
        echo "Or install Python from https://www.python.org/downloads/"
        read -r -p "Press Return to close."
        exit 1
    fi
    mkdir -p "$BASE" && python3 -m venv --clear "$BASE/venv" \
        && "$PY" -m pip install --quiet --upgrade pip \
        && "$PY" -m pip install --quiet -r requirements.txt
    if [ $? -ne 0 ]; then
        echo
        echo "Setup failed. Is there an internet connection?"
        read -r -p "Press Return to close."
        exit 1
    fi
    echo "Setup complete."
fi

echo "Press Ctrl + C to quit."
echo
"$PY" denon_djay_display.py "$@"
echo
read -r -p "Press Return to close."
