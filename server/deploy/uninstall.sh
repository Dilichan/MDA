#!/usr/bin/env bash
# Полное снятие сервера комнат.
#
#   sudo bash uninstall.sh [сайт-nginx]
#
# Возвращает машину в состояние до установки: убирает службу, каталог,
# сертификат, пользователя, открытый порт и строку include из конфига
# nginx. Ничего чужого не трогает — сам nginx, чужие сертификаты и
# остальные сайты остаются как были.
#
# Сертификат уходит вместе со всем остальным: он и есть то, чему доверяет
# приложение. Значит, ссылки, розданные друзьям, после снятия работать
# перестанут — новая установка выпишет новый сертификат и новую ссылку.
# Оставлять ключ на машине, с которой сервер снят, нельзя.

set -euo pipefail

UNIT=/etc/systemd/system/watchsync.service

SITE="${1:-/etc/nginx/sites-available/portal}"

APP_DIR=/opt/watchsync
DATA_DIR=/var/lib/watchsync
NGINX_DIR=/etc/nginx/watchsync.d
TLS_DIR=/etc/watchsync
SERVICE_USER=watchsync

step() { echo; echo "== $1 =="; }
info() { echo "   $1"; }

if [[ $EUID -ne 0 ]]; then
	echo "Запустите через sudo." >&2
	exit 1
fi
exec 9>/run/lock/mda-watchsync-deploy.lock
flock --nonblock 9 || { echo 'Другая операция MDA ещё выполняется.' >&2; exit 1; }
export MDA_DEPLOY_LOCK_FD=9
if [[ -f "$TLS_DIR/compose.env" && -f "$APP_DIR/deploy/runtime.py" ]]; then
    python3 "$APP_DIR/deploy/runtime.py" recover
fi

step "Служба"

# Порт читаем до удаления юнита: потом узнать, что открывать обратно,
# будет неоткуда. Без конвейера — `… | head` под pipefail обрывает левую
# сторону, и скрипт падает на ровном месте.
PORT=""
if [[ -f "$UNIT" ]]; then
	PORT="$(python3 - "$UNIT" <<'PY'
import shlex, sys
for line in open(sys.argv[1], encoding='utf-8'):
    if line.startswith('Environment='):
        for part in shlex.split(line.partition('=')[2]):
            if part.startswith('WATCHSYNC_PORT='):
                value = part.partition('=')[2]
                if value.isdecimal():
                    print(value)
                    raise SystemExit(0)
PY
)"
fi

# Проверяем файл юнита, а не вывод systemctl. `... | grep -q` под
# `set -o pipefail` даёт неудачу именно при совпадении: grep выходит на
# первой же строке, systemctl получает SIGPIPE, и статус конвейера
# становится 141. Ветка «служба есть» не срабатывала никогда — служба
# оставалась в памяти, держала порт, а скрипт бодро писал «снято».
if [[ -f "$UNIT" ]]; then
	# A failed stop is not permission to erase files still owned by a writer.
	systemctl disable --now --quiet watchsync
fi
# A deleted unit file does not stop a previously started Docker container.
if [[ -f "$TLS_DIR/compose.env" ]]; then
	"$APP_DIR/deploy/docker.sh" stop
fi
if [[ -f "$UNIT" ]]; then
	rm -f "$UNIT"
	systemctl daemon-reload
	systemctl reset-failed watchsync 2>/dev/null || true
	info "служба снята"
else
	info "службы не было"
fi

step "Настройка nginx"

if [[ -f "$SITE" ]] && grep -q 'watchsync' "$SITE"; then
	BACKUP="$(mktemp /tmp/watchsync-uninstall.XXXXXX)"
	cp -a "$SITE" "$BACKUP"
	info "создана временная копия для отката проверки"

	# Удаляем ровно свой блок между метками, чужого не касаясь.
	python3 - "$SITE" <<'PY'
import re
import sys

path = sys.argv[1]
text = open(path, encoding="utf-8").read()
cleaned = re.sub(
    r"\n*[ \t]*# >>> watchsync.*?# <<< watchsync[ \t]*\n",
    "\n",
    text,
    flags=re.DOTALL,
)
open(path, "w", encoding="utf-8").write(cleaned)
print("   строка include убрана")
PY

	if nginx -t 2>/dev/null; then
		systemctl reload nginx
		rm -f "$BACKUP"
		info "nginx перезагружен"
	else
		echo "Конфигурация nginx повреждена — возвращаю копию:" >&2
		cp -a "$BACKUP" "$SITE"
		rm -f "$BACKUP"
		nginx -t
		exit 1
	fi
else
	info "в конфиге nginx ничего нашего не было"
fi

rm -rf "$NGINX_DIR"

step "Файлы"

# Keep Docker itself, its shared cache, unrelated containers and images.
# Remove only image tags carrying MDA's ownership label, and never force an
# image still referenced by another container.
if command -v docker >/dev/null && [[ -f "$TLS_DIR/compose.env" ]]; then
	while IFS= read -r image; do
		[[ "$image" =~ ^mda-watchsync:[a-f0-9]{24}$ ]] || continue
		docker image rm "$image" >/dev/null 2>&1 || true
	done < <(docker image ls --filter label=xyz.mda.service=watchsync --format '{{.Repository}}:{{.Tag}}')
fi

rm -rf "$APP_DIR"
info "каталог $APP_DIR удалён"
rm -rf "$DATA_DIR"
info "временные видео $DATA_DIR удалены"

if [[ -d "$TLS_DIR" ]]; then
	rm -rf "$TLS_DIR"
	info "сертификат $TLS_DIR удалён — прежние ссылки больше не действуют"
fi

if id -u "$SERVICE_USER" >/dev/null 2>&1; then
	userdel "$SERVICE_USER" 2>/dev/null || true
	info "пользователь $SERVICE_USER удалён"
fi

step "Порт"

# Открывали порт мы — закрываем тоже мы. Чужих правил не касаемся: ufw
# удаляет ровно то правило, которое добавлял установщик.
UFW_STATUS="$(ufw status 2>/dev/null || true)"
if [[ -n "$PORT" ]] && command -v ufw >/dev/null && [[ "$UFW_STATUS" == *"Status: active"* ]]; then
	ufw delete allow "$PORT/tcp" >/dev/null 2>&1 || true
	info "порт $PORT закрыт в ufw"
else
	info "закрывать нечего"
fi

step "Проверка"

# Отчитываться «снято» обязан тот, кто это проверил. Скрипт уже один раз
# соврал про службу — на слово ему больше не верим ни мы, ни приложение.
LEFT=""
[[ -e "$UNIT" ]] && LEFT="$LEFT $UNIT"
[[ -e "$APP_DIR" ]] && LEFT="$LEFT $APP_DIR"
[[ -e "$DATA_DIR" ]] && LEFT="$LEFT $DATA_DIR"
[[ -e "$TLS_DIR" ]] && LEFT="$LEFT $TLS_DIR"
[[ -e "$NGINX_DIR" ]] && LEFT="$LEFT $NGINX_DIR"

if [[ -n "$LEFT" ]]; then
	echo "Осталось на машине:$LEFT" >&2
	exit 1
fi

info "ничего нашего на машине не осталось"

echo
# Строку ниже читает приложение: по ней оно узнаёт, что снятие дошло до
# конца, а не оборвалось на середине с нулевым кодом возврата.
echo "MDA-SERVER-REMOVED"
echo "Снято полностью."
