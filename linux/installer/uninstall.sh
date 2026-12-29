#!/bin/sh
set -u

assume_yes=0
purge=0
wait_pid=''

show_error() {
    message=$1
    printf 'MDA: %s\n' "$message" >&2
    if command -v kdialog >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        kdialog --title 'MDA' --error "$message" >/dev/null 2>&1 || true
    fi
}

fail() { show_error "$1"; exit 1; }

while [ "$#" -gt 0 ]; do
    case "$1" in
        --yes) assume_yes=1 ;;
        --keep-data) purge=0 ;;
        --purge-data) purge=1 ;;
        --wait-pid)
            shift
            [ "$#" -gt 0 ] || fail 'После --wait-pid нужен номер процесса.'
            wait_pid=$1
            case "$wait_pid" in ''|*[!0-9]*) fail 'Неверный номер процесса.' ;; esac
            ;;
        *) fail "Неизвестный параметр: $1" ;;
    esac
    shift
done

[ -n "${HOME:-}" ] || fail 'Не определена домашняя папка пользователя.'
case "$HOME" in /*) ;; *) fail 'Домашняя папка должна быть абсолютным путём.' ;; esac

if [ -n "${MDA_INSTALL_ROOT:-}" ]; then
    case "$MDA_INSTALL_ROOT" in /*) ;; *) fail 'MDA_INSTALL_ROOT должен быть абсолютным путём.' ;; esac
    [ "$MDA_INSTALL_ROOT" != '/' ] || fail 'Корневая папка не может быть каталогом установки.'
    install_dir="$MDA_INSTALL_ROOT/app"
    data_home="$MDA_INSTALL_ROOT/share"
    config_home="$MDA_INSTALL_ROOT/config"
else
    data_home=${XDG_DATA_HOME:-"$HOME/.local/share"}
    config_home=${XDG_CONFIG_HOME:-"$HOME/.config"}
    case "$data_home" in /*) ;; *) data_home="$HOME/.local/share" ;; esac
    case "$config_home" in /*) ;; *) config_home="$HOME/.config" ;; esac
    install_dir="$HOME/.local/opt/MDA"
fi
applications_dir="$data_home/applications"

if [ "$assume_yes" -ne 1 ]; then
    fail 'Удаление запускается из настроек MDA после подтверждения.'
fi
command -v flock >/dev/null 2>&1 || fail 'В системе нет flock: нельзя безопасно удалить MDA.'
data_dir="$data_home/MDA"
[ ! -L "$data_dir" ] || fail 'Папка данных MDA не должна быть ссылкой.'
umask 077
mkdir -p -- "$data_dir" || fail 'Не удалось открыть папку данных MDA.'
maintenance_file="$data_dir/.mda-maintenance.lock"
[ ! -L "$maintenance_file" ] || fail 'Файл блокировки обслуживания MDA не должен быть ссылкой.'
exec 8<>"$maintenance_file" || fail 'Не удалось начать обслуживание MDA.'
flock -w 10 8 || fail 'MDA ещё восстанавливает службу или уже обновляется. Повторите удаление.'
if [ -n "$wait_pid" ] && [ "$wait_pid" -gt 0 ]; then
    while kill -0 "$wait_pid" 2>/dev/null; do sleep 1; done
fi

# Установка в MDA_INSTALL_ROOT не владеет службой обычного профиля.
if [ -z "${MDA_INSTALL_ROOT:-}" ]; then
    systemctl --user stop mda.service >/dev/null 2>&1 || true
fi

# The helper owns the same profile lease itself. Run it before we acquire
# fd9, then reacquire fd9 below: a concurrent launch makes removal refuse.
# Never erase the recovery mapping while external user files still need it.
if [ -x "$install_dir/MDA.AppImage" ]; then
    "$install_dir/MDA.AppImage" --recover-files \
        || fail 'Не удалось восстановить незавершённые файлы. Данные MDA сохранены.'
fi

# Keep the same inode as SingleInstance until every destructive step is
# complete. Purge leaves only this empty lock file, so a competing launch
# cannot open a new lock inode while the old owner is deleting the profile.
lock_file="$data_dir/.mda-single-instance.lock"
[ ! -L "$lock_file" ] || fail 'Файл блокировки MDA не должен быть ссылкой.'
exec 9<>"$lock_file" || fail 'Не удалось проверить, запущена ли MDA.'
flock -n 9 || fail 'MDA сейчас работает. Закройте её и повторите удаление.'
: > "$lock_file" || fail 'Не удалось очистить прежнюю запись запуска MDA.'

# Exact installer-owned staging names only, under the same exclusive leases
# as installation. User files and arbitrary system TMPDIR entries are kept.
for base in "$install_dir/MDA.AppImage" "$install_dir/uninstall.sh" \
    "$applications_dir/mda.desktop" "$data_home/icons/hicolor/256x256/apps/mda.png" \
    "$config_home/autostart/mda.desktop"; do
    for stale in "$base".new.*; do
        suffix=${stale#"$base".new.}
        case "$suffix" in ''|*[!0-9]*) continue ;; esac
        [ -f "$stale" ] && [ ! -L "$stale" ] || continue
        rm -f -- "$stale" || fail 'Не удалось убрать остаток прежней установки.'
    done
done
for stale in "$install_dir"/.mda-install.*; do
    suffix=${stale##*/.mda-install.}
    case "$suffix" in ??????????) ;; *) continue ;; esac
    case "$suffix" in *[!a-zA-Z0-9]*) continue ;; esac
    [ -d "$stale" ] && [ ! -L "$stale" ] || continue
    rm -rf -- "$stale" || fail 'Не удалось убрать рабочую папку прежней установки.'
done

if [ -z "${MDA_INSTALL_ROOT:-}" ]; then
    systemctl --user disable mda.service >/dev/null 2>&1 || true
fi
rm -f -- "$config_home/systemd/user/mda.service"
if [ -z "${MDA_INSTALL_ROOT:-}" ]; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

rm -f -- "$applications_dir/mda.desktop" 2>/dev/null || true
rm -f -- "$data_home/icons/hicolor/256x256/apps/mda.png" 2>/dev/null || true
rm -f -- "$config_home/autostart/mda.desktop" 2>/dev/null || true
rm -f -- "$data_home/MDA/launcher.json" 2>/dev/null || true

# Плагин — часть приложения, а не данные человека. Удаляем только каталог,
# чей manifest одновременно называет MDA и автора проекта. Decky отдаёт
# каталог плагина root, поэтому снять его просим сам Decky через AppImage —
# до того, как AppImage удалён. Не вышло — говорим об этом, а не молчим.
plugin="$HOME/homebrew/plugins/MDA"
plugin_left=0
if [ -f "$plugin/plugin.json" ] \
    && grep -q '"name"[[:space:]]*:[[:space:]]*"MDA"' "$plugin/plugin.json" \
    && grep -q '"author"[[:space:]]*:[[:space:]]*"Dilichan"' "$plugin/plugin.json"; then
    if [ -x "$install_dir/MDA.AppImage" ]; then
        "$install_dir/MDA.AppImage" --remove-decky-plugin >/dev/null 2>&1 || true
    fi
    rm -rf -- "$plugin" 2>/dev/null || true
    [ -e "$plugin" ] && plugin_left=1
fi

rm -f -- "$install_dir/MDA.AppImage" "$install_dir/uninstall.sh"
rmdir -- "$install_dir" 2>/dev/null || true

if [ "$purge" -eq 1 ]; then
    find "$data_dir" -mindepth 1 -maxdepth 1 ! -name '.mda-single-instance.lock' ! -name '.mda-maintenance.lock' \
        -exec rm -rf -- {} + || fail 'Не удалось удалить данные MDA.'
fi

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$data_home/applications" >/dev/null 2>&1 || true
if [ "$plugin_left" -eq 1 ]; then
    fail 'MDA удалена, но плагин MDA остался в Decky Loader. Удалите его в настройках Decky: «Плагины» → MDA → «Удалить».'
fi
exit 0
