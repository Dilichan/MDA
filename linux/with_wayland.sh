#!/usr/bin/env bash
# Run a command with an isolated, software-rendered Weston and XWayland.
set -euo pipefail

: "${XDG_RUNTIME_DIR:?the container runner must supply a private runtime directory}"
mkdir -p -m 1777 /tmp/.X11-unix
wayland_socket=wayland-mda-test
export XDG_SESSION_TYPE=wayland
export QT_QPA_PLATFORM=wayland
export LIBGL_ALWAYS_SOFTWARE=1
unset DISPLAY WAYLAND_DISPLAY WAYLAND_SOCKET

log="$XDG_RUNTIME_DIR/weston.log"
audio_log="$XDG_RUNTIME_DIR/pulseaudio.log"
audio_socket="$XDG_RUNTIME_DIR/mda-pulse"
export PULSE_SERVER="unix:$audio_socket"
pulseaudio --daemonize=no --exit-idle-time=-1 --use-pid-file=no --disable-shm=true -n \
    -L "module-null-sink sink_name=mda_test" \
    -L "module-native-protocol-unix socket=$audio_socket auth-anonymous=1" >"$audio_log" 2>&1 &
audio=$!
weston --backend=headless-backend.so --use-pixman --xwayland \
    --width=1280 --height=720 --socket="$wayland_socket" --no-config --idle-time=0 --log="$log" &
compositor=$!

cleanup() {
    kill "$compositor" 2>/dev/null || true
    kill "$audio" 2>/dev/null || true
    wait "$compositor" 2>/dev/null || true
    wait "$audio" 2>/dev/null || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

deadline=$((SECONDS + 15))
while kill -0 "$compositor" "$audio" 2>/dev/null && ((SECONDS < deadline)); do
    if [[ -S "$XDG_RUNTIME_DIR/$wayland_socket" && -S "$audio_socket" && -f "$log" ]]; then
        DISPLAY=$(sed -nE 's/.*xserver listening on display (:[0-9]+)$/\1/p' "$log" | tail -1)
        if [[ -n "$DISPLAY" ]] && timeout 2s xdpyinfo -display "$DISPLAY" >/dev/null 2>&1 \
            && [[ "$(timeout 2s pactl get-default-sink 2>/dev/null)" == mda_test ]]; then
            export DISPLAY
            # App checks replace XDG_RUNTIME_DIR to isolate their own sockets.
            export WAYLAND_DISPLAY="$XDG_RUNTIME_DIR/$wayland_socket"
            printf 'Weston, XWayland %s and PulseAudio test sink ready\n' "$DISPLAY"
            "$@"
            exit
        fi
    fi
    sleep 0.1
done

printf 'Wayland test display or audio sink did not become ready\n' >&2
if [[ -f "$log" ]]; then
    tail -30 "$log" >&2
fi
if [[ -f "$audio_log" ]]; then
    tail -20 "$audio_log" >&2
fi
exit 1
