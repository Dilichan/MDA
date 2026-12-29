#!/usr/bin/env bash
# Configure the installed Docker service without uploading source or rebuilding.
set -Eeuo pipefail
ROOM_MB="${1:-}"
MIN_ROOM_MB="${2:-1024}"
[[ $EUID -eq 0 ]] || { echo 'Запустите через sudo.' >&2; exit 1; }
exec 9>/run/lock/mda-watchsync-deploy.lock
flock --nonblock 9 || { echo 'Другая операция MDA ещё выполняется.' >&2; exit 1; }
export MDA_DEPLOY_LOCK_FD=9
[[ "$ROOM_MB" =~ ^[0-9]+$ && "$MIN_ROOM_MB" =~ ^[0-9]+$ && ${#ROOM_MB} -lt 13 ]] || { echo 'Неверный размер комнаты.' >&2; exit 1; }
if [[ "$ROOM_MB" != 0 && "$ROOM_MB" -lt "$MIN_ROOM_MB" ]]; then
    echo "Размер комнаты — не меньше ${MIN_ROOM_MB} МБ." >&2
    exit 1
fi
[[ -f /etc/watchsync/compose.env && -f /opt/watchsync/deploy/runtime.py ]] || {
    echo 'Сначала обновите сервер: настройка требует установки Docker-версии.' >&2
    exit 1
}
BYTES=$((10#$ROOM_MB * 1024 * 1024))
python3 /opt/watchsync/deploy/runtime.py configure "$BYTES"
echo "MDA-SERVER-ROOM $BYTES"
