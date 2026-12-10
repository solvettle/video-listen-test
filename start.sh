#!/bin/bash
set -e
export XDG_RUNTIME_DIR=/tmp/xdg-$(id -u)
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
pulseaudio --check 2>/dev/null || pulseaudio -n -D --exit-idle-time=-1 --disallow-exit --load="module-native-protocol-unix" --load="module-null-sink sink_name=rec"
sleep 1
pactl set-default-sink rec || true
pactl info | grep -i "default sink" || true
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
export DISPLAY=:99
sleep 1
echo "starting uvicorn on ${PORT:-10000}"
exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-10000}"
