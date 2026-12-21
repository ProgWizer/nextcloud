#!/bin/sh
set -eu
umask 007
mkdir -p "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"
pulseaudio --start --exit-idle-time=-1 --log-target=stderr
exec xvfb-run -a -s "-screen 0 1280x800x24" python -m telemost_worker
