#!/bin/bash
set -e
export XDG_RUNTIME_DIR=/tmp/xdg-$(id -u)
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"
pulseaudio -D --exit-idle-time=-1 --disallow-exit
sleep 1
pactl load-module module-null-sink sink_name=rec sink_properties=device.description=rec
pactl set-default-sink rec
exec xvfb-run -a -s "-screen 0 1280x900x24" uvicorn app:app --host 0.0.0.0 --port "${PORT:-10000}"
