#!/usr/bin/env bash
# Install/update the single Docker deployment; migrate an old venv service.
# Existing uploads, diagnostics, analytics and the certificate remain outside
# the image. No running VPS is changed until this script is explicitly run.
set -Eeuo pipefail
umask 077
MODE=nginx
ROOM_MB=""
ROOM_OPTIONS=()
if [[ ${4+x} != x ]]; then ROOM_OPTIONS=(--preserve-room-limit); fi
if [[ "${1:-}" == --standalone ]]; then
    MODE=standalone
    PORT="${2:-8443}"
    ADDRESS="${3:-}"
    ROOM_MB="${4:-1024}"
    MIN_ROOM_MB="${5:-1024}"
    SITE=""
    DOMAIN=""
else
    SITE="${1:-/etc/nginx/sites-available/portal}"
    PORT="${2:-8123}"
    DOMAIN="${3:-}"
    ADDRESS=""
    ROOM_MB="${4:-1024}"
    MIN_ROOM_MB=1024
fi
APP_DIR=/opt/watchsync
DATA_DIR=/var/lib/watchsync
TLS_DIR=/etc/watchsync
NGINX_DIR=/etc/nginx/watchsync.d
UNIT=/etc/systemd/system/watchsync.service
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MARK_BEGIN="    # >>> watchsync (совместный просмотр)"
MARK_END="    # <<< watchsync"
STEP=Подготовка
TXN=""
CUTOVER=0
APP_PUBLISHED=0
NGINX_CHANGED=0
OLD_ACTIVE=0
OLD_IMAGE=""
INSTALL_RECORDED=0
KEEP_TXN=0
step() { STEP="$1"; echo; echo "== $1 =="; }
info() { echo "   $1"; }
complete() {
    python3 "$SOURCE_DIR/deploy/runtime.py" install-mark committed
    INSTALL_RECORDED=0
    CUTOVER=0
    TXN=""
    # Retain at most the current and previous owned image for rollback. Do not
    # prune a shared daemon/cache or force removal of an image in use.
    while IFS= read -r image; do
        [[ "$image" =~ ^mda-watchsync:[a-f0-9]{24}$ ]] || continue
        [[ "$image" == "$IMAGE" || "$image" == "$OLD_IMAGE" ]] && continue
        docker image rm "$image" >/dev/null 2>&1 || true
    done < <(docker image ls --filter label=xyz.mda.service=watchsync --format '{{.Repository}}:{{.Tag}}')
}
cleanup() {
    status=$?
    trap - EXIT
    if (( status != 0 )); then
        echo "Установка остановилась: $STEP. Данные сервера сохранены." >&2
        if (( INSTALL_RECORDED )); then
            if ! python3 "$SOURCE_DIR/deploy/runtime.py" install-rollback; then
                # An unconfirmed stop is not permission to replace source/TLS
                # or discard the only rollback copy. Next operation recovers.
                KEEP_TXN=1
                echo 'Откат отложен: завершение службы не подтверждено; копия сохранена.' >&2
            fi
        fi
    fi
    if (( ! KEEP_TXN )) && [[ -n "$TXN" && "$TXN" == /opt/.mda-install-* && -d "$TXN" ]]; then
        rm -rf -- "$TXN"
    fi
    exit "$status"
}
trap cleanup EXIT
[[ $EUID -eq 0 ]] || { echo 'Запустите через sudo.' >&2; exit 1; }
exec 9>/run/lock/mda-watchsync-deploy.lock
flock --nonblock 9 || { echo 'Другая операция MDA ещё выполняется.' >&2; exit 1; }
export MDA_DEPLOY_LOCK_FD=9
if command -v python3 >/dev/null; then
    # The installed app may have been renamed when the previous process died.
    # Recovery therefore belongs to this fresh staged bundle, before any build.
    python3 "$SOURCE_DIR/deploy/runtime.py" recover
fi
[[ "$PORT" =~ ^[0-9]+$ && "$PORT" -ge 1 && "$PORT" -le 65535 ]] || { echo 'Неверный порт.' >&2; exit 1; }
[[ "$ROOM_MB" =~ ^[0-9]+$ && "$MIN_ROOM_MB" =~ ^[0-9]+$ ]] || { echo 'Неверный размер комнаты.' >&2; exit 1; }
if [[ "$ROOM_MB" != 0 && "$ROOM_MB" -lt "$MIN_ROOM_MB" ]]; then
    echo "Размер комнаты — не меньше ${MIN_ROOM_MB} МБ." >&2
    exit 1
fi
command -v systemctl >/dev/null || { echo 'Нужен systemd.' >&2; exit 1; }
command -v apt-get >/dev/null || { echo 'Поддерживаются Debian и Ubuntu.' >&2; exit 1; }
if [[ "$MODE" == nginx ]]; then
    [[ -f "$SITE" ]] && command -v nginx >/dev/null || { echo 'Не найден существующий сайт nginx.' >&2; exit 1; }
fi

step 'Docker и системные инструменты'
MISSING=()
for package in python3 openssl curl; do command -v "$package" >/dev/null || MISSING+=("$package"); done
command -v ip >/dev/null || MISSING+=(iproute2)
if (( ${#MISSING[@]} )); then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${MISSING[@]}" ca-certificates
fi
python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else "Для служебных команд нужен Python 3.10 или новее.")'
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    # Signed official package repository; never curl|sh or replace an existing
    # daemon.json, Docker data root, firewall policy or unrelated containers.
    . /etc/os-release
    [[ "$ID" == debian || "$ID" == ubuntu ]] || { echo 'Поддерживаются Debian и Ubuntu.' >&2; exit 1; }
    install -m 0755 -d /etc/apt/keyrings
    if [[ ! -f /etc/apt/keyrings/mda-docker.asc ]]; then
        curl --fail --silent --show-error --location "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/mda-docker.asc
        chmod 0644 /etc/apt/keyrings/mda-docker.asc
    fi
    if [[ ! -f /etc/apt/sources.list.d/mda-docker.sources ]]; then
        printf 'Types: deb\nURIs: https://download.docker.com/linux/%s\nSuites: %s\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/mda-docker.asc\n' \
            "$ID" "$VERSION_CODENAME" "$(dpkg --print-architecture)" > /etc/apt/sources.list.d/mda-docker.sources
    fi
    apt-get update -qq
    if command -v docker >/dev/null; then
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker-compose-plugin
    else
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
        systemctl enable --now docker
    fi
fi
docker info >/dev/null || { echo 'Docker daemon недоступен.' >&2; exit 1; }
# raw env_file prevents Compose interpolation of secrets and needs v2.30+.
COMPOSE_VERSION="$(docker compose version --short)"
python3 - "$COMPOSE_VERSION" <<'PY'
import re, sys
parts = re.match(r'v?(\d+)\.(\d+)', sys.argv[1])
if parts is None or tuple(map(int, parts.groups())) < (2, 30):
    raise SystemExit('Нужен Docker Compose 2.30 или новее.')
PY
if docker inspect mda-watchsync >/dev/null 2>&1; then
    [[ "$(docker inspect --format '{{index .Config.Labels "xyz.mda.service"}}' mda-watchsync)" == watchsync ]] \
        || { echo 'Имя контейнера mda-watchsync занято другим приложением.' >&2; exit 1; }
fi
if [[ "$MODE" == standalone ]]; then
    [[ -n "$ADDRESS" ]] || ADDRESS="$(ip -4 route get 1.1.1.1 | awk '/src/ {for(i=1;i<=NF;i++)if($i=="src"){print $(i+1);exit}}')"
    [[ -n "$ADDRESS" ]] || { echo 'Укажите адрес сервера.' >&2; exit 1; }
else
    [[ -n "$DOMAIN" ]] || DOMAIN="$(grep -m1 -oP 'server_name\s+\K[^;\s]+' "$SITE" || true)"
    [[ -n "$DOMAIN" && "$DOMAIN" != _ ]] || { echo 'Укажите домен существующего сайта.' >&2; exit 1; }
    ADDRESS="$DOMAIN"
fi
# Validate untrusted address before passing it to openssl, sed or a unit file.
python3 - "$ADDRESS" <<'PY'
import ipaddress, re, sys
address = sys.argv[1]
try:
    ipaddress.ip_address(address)
except ValueError:
    if len(address) > 253 or not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?', address):
        raise SystemExit('Неверный адрес сервера.')
PY
id -u watchsync >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin watchsync
for path in "$APP_DIR" "$TLS_DIR" "$TLS_DIR/tls" "$TLS_DIR/cert.pem" "$TLS_DIR/key.pem" "$TLS_DIR/tls/cert.pem" "$TLS_DIR/tls/key.pem" "$DATA_DIR" "$DATA_DIR/uploads" "$DATA_DIR/diagnostics" "$DATA_DIR/analytics"; do
    [[ ! -L "$path" ]] || { echo 'Каталог сервера неожиданно является ссылкой.' >&2; exit 1; }
done
TXN="$(mktemp -d /opt/.mda-install-XXXXXXXXXX)"
mkdir "$TXN/new"
cp -r "$SOURCE_DIR/app" "$SOURCE_DIR/deploy" "$TXN/new/"
cp "$SOURCE_DIR/requirements.txt" "$TXN/new/"
find "$TXN/new" -name __pycache__ -type d -prune -exec rm -rf {} +
chown -R root:root "$TXN/new"
chmod 0755 "$TXN/new/deploy/"*.sh
if systemctl is-active --quiet watchsync.service; then OLD_ACTIVE=1; fi
INSTALL_RECORDED=1
python3 "$SOURCE_DIR/deploy/runtime.py" install-begin "$TXN" "$$" "$OLD_ACTIVE" "$SITE"
SOURCE_ID="$(tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C "$TXN/new" -cf - app deploy requirements.txt | sha256sum | cut -c1-24)"
step 'Сборка production-образа; прежний сервер продолжает работать'
docker build --label xyz.mda.service=watchsync --label "xyz.mda.source=$SOURCE_ID" \
    --iidfile "$TXN/image-id" -f "$TXN/new/deploy/Dockerfile" "$TXN/new"
IMAGE_ID="$(cat "$TXN/image-id")"
[[ "$IMAGE_ID" =~ ^sha256:[a-f0-9]{64}$ ]] || { echo 'Сборщик не подтвердил идентичность образа.' >&2; exit 1; }
# The source hash alone is not immutable: a new base/dependency can produce a
# different image from the same source. Keep old rollback references stable.
IMAGE="mda-watchsync:${IMAGE_ID:7:24}"
docker tag "$IMAGE_ID" "$IMAGE"
[[ ! -f "$UNIT" ]] || cp -a "$UNIT" "$TXN/old-unit"
[[ ! -d "$TLS_DIR" ]] || cp -a "$TLS_DIR" "$TXN/old-config"
if [[ "$MODE" == nginx && -d "$NGINX_DIR" ]]; then cp -a "$NGINX_DIR" "$TXN/old-nginx"; fi
if [[ -f "$TLS_DIR/compose.env" ]]; then
    OLD_IMAGE="$(sed -n 's/^MDA_IMAGE=\(mda-watchsync:[a-f0-9]\{24\}\)$/\1/p' "$TLS_DIR/compose.env")"
fi
python3 "$SOURCE_DIR/deploy/runtime.py" install-mark prepared

step 'Передача службы Docker; сохранение данных'
# Stop before replacing code or reading SQLite: native workers receive SIGTERM
# and the existing service owner must physically exit before cutover.
if [[ -f "$UNIT" ]]; then systemctl stop watchsync.service; fi
CUTOVER=1
python3 "$SOURCE_DIR/deploy/runtime.py" install-mark cutover
[[ ! -d "$APP_DIR" ]] || mv "$APP_DIR" "$TXN/old-app"
mv "$TXN/new" "$APP_DIR"
APP_PUBLISHED=1
mkdir -p "$TLS_DIR/tls" "$DATA_DIR/uploads" "$DATA_DIR/diagnostics" "$DATA_DIR/analytics"
chmod 0700 "$TLS_DIR" "$DATA_DIR" "$DATA_DIR/uploads" "$DATA_DIR/diagnostics" "$DATA_DIR/analytics"
chown root:root "$TLS_DIR"
# Preserve existing account ownership and TLS fingerprint during migration.
chown -R watchsync:watchsync "$DATA_DIR" "$TLS_DIR/tls"
find "$DATA_DIR" -type d -exec chmod 0700 {} +
find "$DATA_DIR" -type f -exec chmod 0600 {} +
if [[ "$MODE" == standalone ]]; then
    if [[ ! -f "$TLS_DIR/tls/cert.pem" && -f "$TLS_DIR/cert.pem" && -f "$TLS_DIR/key.pem" ]]; then
        cp -a "$TLS_DIR/cert.pem" "$TLS_DIR/tls/cert.pem"
        cp -a "$TLS_DIR/key.pem" "$TLS_DIR/tls/key.pem"
    fi
    if [[ ! -f "$TLS_DIR/tls/cert.pem" || ! -f "$TLS_DIR/tls/key.pem" ]]; then
        if [[ "$ADDRESS" == *:* || "$ADDRESS" =~ ^[0-9.]+$ ]]; then SAN="IP:$ADDRESS"; else SAN="DNS:$ADDRESS"; fi
        openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
            -keyout "$TLS_DIR/tls/key.pem" -out "$TLS_DIR/tls/cert.pem" \
            -subj "/CN=$ADDRESS" -addext "subjectAltName=$SAN" 2>/dev/null
    fi
    chown -R watchsync:watchsync "$TLS_DIR/tls"
    chmod 0700 "$TLS_DIR/tls"
    chmod 0600 "$TLS_DIR/tls/key.pem"
    chmod 0644 "$TLS_DIR/tls/cert.pem"
fi
python3 "$APP_DIR/deploy/runtime.py" install-config "$MODE" "$PORT" "$ADDRESS" "$ROOM_MB" "$MIN_ROOM_MB" "$IMAGE" "${ROOM_OPTIONS[@]}"
docker compose --project-name mda-watchsync --env-file "$TLS_DIR/compose.env" --file "$APP_DIR/deploy/compose.yaml" config --quiet
systemctl daemon-reload
systemctl enable --quiet watchsync.service
systemctl start watchsync.service
for attempt in $(seq 1 150); do
    if "$APP_DIR/deploy/docker.sh" health >/dev/null 2>&1; then break; fi
    if systemctl is-failed --quiet watchsync.service; then
        journalctl -u watchsync.service -n 15 --no-pager >&2
        exit 1
    fi
    if (( attempt == 150 )); then echo 'Служба не подтвердила готовность.' >&2; exit 1; fi
    (( attempt % 10 )) || info 'Ожидаю подтверждения готовности контейнера'
    sleep 1
done
info 'Служба Docker отвечает; прежние данные и сертификат сохранены'
answers() {
    python3 - "$1" "${2:-}" <<'PY' >/dev/null 2>&1
import ssl, sys, urllib.request
context = ssl._create_unverified_context() if sys.argv[2] == 'свой' else ssl.create_default_context()
urllib.request.urlopen(sys.argv[1], context=context, timeout=5).read(65536)
PY
}
if [[ "$MODE" == standalone ]]; then
    UFW_STATUS="$(ufw status 2>/dev/null || true)"
    if command -v ufw >/dev/null && [[ "$UFW_STATUS" == *'Status: active'* ]]; then ufw allow "$PORT/tcp" >/dev/null; fi
    FINGERPRINT="$(openssl x509 -in "$TLS_DIR/tls/cert.pem" -noout -fingerprint -sha256 | cut -d= -f2 | tr -d ':' | tr 'A-Z' 'a-z')"
    PUBLIC_ADDRESS="$ADDRESS"
    [[ "$ADDRESS" != *:* ]] || PUBLIC_ADDRESS="[$ADDRESS]"
    echo "MDA-SERVER-ADDRESS wss://$PUBLIC_ADDRESS:$PORT/ws"
    echo "MDA-SERVER-FINGERPRINT sha256:$FINGERPRINT"
    complete
    exit 0
fi
step "Подключение к nginx"

BACKUP="$TXN/nginx-site"
NGINX_CHANGED=1
python3 "$SOURCE_DIR/deploy/runtime.py" install-mark nginx
mkdir -p "$NGINX_DIR"
sed "s/127\.0\.0\.1:8123/127.0.0.1:$PORT/g" "$SOURCE_DIR/deploy/nginx-watchsync.conf" \
	> "$NGINX_DIR/room.conf"
info "создана временная копия для отката проверки"

# Строка include вставляется в первый блок server с TLS — там, где уже
# настроен сертификат. Разбор конфига делается на Python: sed на вложенных
# скобках слишком легко ошибается.
python3 - "$SITE" "$MARK_BEGIN" "$MARK_END" <<'PY'
import re
import sys

path, mark_begin, mark_end = sys.argv[1], sys.argv[2], sys.argv[3]
text = open(path, encoding="utf-8").read()

if "watchsync" in text:
    print("   include уже на месте")
    raise SystemExit(0)

# Ищем строку server_name внутри блока, где есть ssl_certificate.
blocks = list(re.finditer(r"server\s*\{", text))
target = None
for match in blocks:
    depth, index = 0, match.end() - 1
    while index < len(text):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                break
        index += 1
    body = text[match.start():index]
    if "ssl_certificate" in body:
        target = (match.start(), index, body)
        break

if target is None:
    print("   НЕ НАЙДЕН блок server с сертификатом — правьте вручную")
    raise SystemExit(1)

start, end, body = target
anchor = re.search(r"^[ \t]*server_name[^;]*;[ \t]*$", body, re.MULTILINE)
if anchor is None:
    print("   в блоке нет server_name — правьте вручную")
    raise SystemExit(1)

insert_at = start + anchor.end()
addition = f"\n\n{mark_begin}\n    include /etc/nginx/watchsync.d/*.conf;\n{mark_end}"
open(path, "w", encoding="utf-8").write(text[:insert_at] + addition + text[insert_at:])
print("   include добавлен")
PY

if ! nginx -t 2>/dev/null; then
	echo "Конфигурация nginx стала неверной — возвращаю как было:" >&2
	nginx -t || true
	echo "Изменения отменены, nginx не перезагружался." >&2
	exit 1
fi

systemctl reload nginx
info "nginx перезагружен"

# ------------------------------------------------------------------ проверка

step "Проверка"

if answers "http://127.0.0.1:$PORT/healthz"; then
	info "сервер отвечает локально"
else
	echo "Сервер не отвечает на 127.0.0.1:$PORT" >&2
	exit 1
fi

if [[ -n "$DOMAIN" ]] && answers "https://$DOMAIN/watch/healthz"; then
	info "снаружи доступен: https://$DOMAIN/watch/healthz"
	echo
	echo "   Адрес для приложения:"
	echo "     wss://$DOMAIN/watch/ws"
else
	info "через nginx проверить не удалось — проверьте вручную"
fi

echo
# Каталог комплекта приложение удаляет сразу после установки: путь к
# нему в подсказке вёл бы в никуда.
echo "Установлено в $APP_DIR. Снять: в приложении «Сервера» → «Удалить с сервера»"
echo "или руками — sudo bash deploy/uninstall.sh из комплекта сервера."
complete
