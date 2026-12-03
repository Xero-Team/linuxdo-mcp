#!/bin/sh
# Start a virtual display for the headful Chromium the clearance refresh needs.
set -eu

if [ -z "${DISPLAY:-}" ] && [ -z "${WAYLAND_DISPLAY:-}" ] && command -v Xvfb >/dev/null 2>&1; then
    Xvfb :99 -screen 0 1280x900x24 -nolisten tcp +extension GLX >/dev/null 2>&1 &
    export DISPLAY=:99
    # Chromium connects to the display as soon as it starts, so wait for the socket.
    for _ in 1 2 3 4 5; do
        [ -S /tmp/.X11-unix/X99 ] && break
        sleep 1
    done
fi

exec "$@"
