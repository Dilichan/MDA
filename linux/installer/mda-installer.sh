#!/bin/sh
# Установщик внутри AppImage: AppRun зовёт его, когда файл назван .run.
# APPIMAGE и APPDIR задаёт runtime type-2, а не аргументы пользователя.
set -u

version='@MDA_INSTALLER_VERSION@'
assume_yes=0
launch=1
update=0
wait_pid=''

show_error() {
    message=$1
    printf 'MDA: %s\n' "$message" >&2
    [ "$assume_yes" -eq 1 ] && return
    if command -v kdialog >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        kdialog --title 'MDA' --error "$message" >/dev/null 2>&1 || true
    elif command -v zenity >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        zenity --error --title='MDA' --text="$message" >/dev/null 2>&1 || true
    fi
}

fail() {
    show_error "$1"
    exit 1
}

show_info() {
    message=$1
    if [ "$assume_yes" -eq 1 ]; then
        printf '%s\n' "$message"
        return
    fi
    if command -v kdialog >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        kdialog --title 'MDA' --msgbox "$message" >/dev/null 2>&1 || true
    elif command -v zenity >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        zenity --info --title='MDA' --text="$message" >/dev/null 2>&1 || true
    else
        printf '%s\n' "$message"
    fi
}

confirm_install() {
    [ "$assume_yes" -eq 1 ] && return 0
    message="Установить MDA $version для текущего пользователя?

Программа и ярлык останутся в домашней папке после обновления SteamOS. Настройки и загрузки при переустановке не удаляются."
    if command -v kdialog >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        kdialog --title 'Установка MDA' --yesno "$message"
        return $?
    fi
    if command -v zenity >/dev/null 2>&1 && { [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; }; then
        zenity --question --title='Установка MDA' --text="$message"
        return $?
    fi
    if [ -t 0 ]; then
        printf '%s [y/N] ' "$message"
        IFS= read -r answer
        case "$answer" in y|Y|yes|YES|д|Д|да|ДА) return 0 ;; esac
        return 1
    fi
    fail 'Нет графического диалога. Запустите файл из терминала или добавьте ключ --yes.'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --yes) assume_yes=1 ;;
        --no-launch) launch=0 ;;
        --launch) launch=1 ;;
        --update) update=1; assume_yes=1 ;;
        --wait-pid)
            shift
            [ "$#" -gt 0 ] || fail 'После --wait-pid нужен номер процесса.'
            wait_pid=$1
            case "$wait_pid" in ''|*[!0-9]*) fail 'Неверный номер процесса.' ;; esac
            ;;
        --version) printf '%s\n' "$version"; exit 0 ;;
        --help)
            printf '%s\n' 'MDA Linux installer' '' '  --yes        установить без вопроса' '  --no-launch  не запускать после установки' '  --version    показать версию'
            exit 0
            ;;
        *) fail "Неизвестный параметр: $1" ;;
    esac
    shift
done

[ -n "${HOME:-}" ] || fail 'Не определена домашняя папка пользователя.'
case "$HOME" in /*) ;; *) fail 'Домашняя папка должна быть абсолютным путём.' ;; esac
if [ "$(id -u)" -eq 0 ] && [ "${MDA_ALLOW_ROOT:-0}" != '1' ]; then
    fail 'Не запускайте установщик через sudo: MDA ставится только для текущего пользователя.'
fi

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
icons_dir="$data_home/icons/hicolor/256x256/apps"
desktop_file="$applications_dir/mda.desktop"
icon_file="$icons_dir/mda.png"
appimage="$install_dir/MDA.AppImage"
uninstaller="$install_dir/uninstall.sh"

if ! confirm_install; then
    exit 0
fi

command -v sha256sum >/dev/null 2>&1 || fail 'В системе нет sha256sum: нельзя проверить целостность программы.'
[ -n "${APPIMAGE:-}" ] && [ -f "$APPIMAGE" ] || fail 'Не найден файл установщика AppImage.'
[ -n "${APPDIR:-}" ] && [ -d "$APPDIR" ] || fail 'Не найдено содержимое установщика AppImage.'
case "$APPIMAGE" in /*) ;; *) fail 'Путь к установщику должен быть абсолютным.' ;; esac
case "$APPDIR" in /*) ;; *) fail 'Путь к содержимому должен быть абсолютным.' ;; esac
for required in mda.png uninstall.sh; do
    [ -f "$APPDIR/$required" ] || fail "Установщик повреждён: нет $required."
done
# Feed stdin so GNU filename escaping cannot prefix a backslash to the digest.
expected_sha256=$(sha256sum < "$APPIMAGE" | awk '{print $1}')

# Keep the maintenance inode after exit: deleting it would let recovery open
# another inode while an installer still owns the old one. The kernel releases
# this lease on failure, signal or process death; there is no stale busy flag.
command -v flock >/dev/null 2>&1 || fail 'В системе нет flock: нельзя безопасно заменить работающую MDA.'
[ ! -L "$data_home/MDA" ] || fail 'Папка данных MDA не должна быть ссылкой.'
umask 077
mkdir -p -- "$data_home/MDA" || fail 'Не удалось открыть папку данных MDA.'
maintenance_file="$data_home/MDA/.mda-maintenance.lock"
[ ! -L "$maintenance_file" ] || fail 'Файл блокировки обслуживания MDA не должен быть ссылкой.'
exec 8<>"$maintenance_file" || fail 'Не удалось начать обслуживание MDA.'
flock -w 10 8 || fail 'MDA ещё восстанавливает службу или уже обновляется. Повторите установку.'

if [ -n "$wait_pid" ] && [ "$wait_pid" -gt 0 ]; then
    while kill -0 "$wait_pid" 2>/dev/null; do sleep 1; done
fi
if [ -z "${MDA_INSTALL_ROOT:-}" ]; then
    systemctl --user stop mda.service >/dev/null 2>&1 || true
fi

# Тот же flock, что SingleInstance держит на каталоге данных. Проверка PID
# ошибается после аварии или повторного использования номера процесса; замок
# сам освобождается ядром. Держим его до конца записи, чтобы новый экземпляр
# не начал работать с файлами прямо во время переустановки.
lock_file="$data_home/MDA/.mda-single-instance.lock"
[ ! -L "$lock_file" ] || fail 'Файл блокировки MDA не должен быть ссылкой.'
exec 9<>"$lock_file" || fail 'Не удалось проверить, запущена ли MDA.'
if ! flock -n 9; then
    fail 'MDA сейчас работает. Закройте её окно и фоновую службу, затем повторите установку.'
fi

mkdir -p -- "$install_dir" "$applications_dir" "$icons_dir" || fail 'Не удалось создать папки установки.'

# Both kernel leases are held. No live installer or application can own a
# stage here; do not scan the system-wide TMPDIR for unowned legacy names.
autostart_file="$config_home/autostart/mda.desktop"
for base in "$appimage" "$uninstaller" "$desktop_file" "$icon_file" "$autostart_file"; do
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

stage=$(mktemp -d "$install_dir/.mda-install.XXXXXXXXXX") || fail 'Не удалось создать временную папку.'
cleanup() {
    rm -f -- "$appimage.new.$$" "$uninstaller.new.$$" "$desktop_file.new.$$" \
        "$icon_file.new.$$" "$autostart_file.new.$$"
    rm -rf -- "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
cp -- "$APPIMAGE" "$stage/MDA.AppImage" || fail 'Не удалось подготовить программу к установке.'
cp -- "$APPDIR/mda.png" "$APPDIR/uninstall.sh" "$stage/" \
    || fail 'Не удалось подготовить файлы установщика.'
actual_sha256=$(sha256sum < "$stage/MDA.AppImage" | awk '{print $1}')
[ "$actual_sha256" = "$expected_sha256" ] || fail 'Установщик повреждён: контрольная сумма программы не совпала.'

install_file() {
    source_file=$1
    target_file=$2
    file_mode=$3
    staged_file="$target_file.new.$$"
    rm -f -- "$staged_file"
    cp -- "$source_file" "$staged_file" || fail "Не удалось записать $target_file."
    chmod "$file_mode" "$staged_file" || fail "Не удалось выставить права $target_file."
    mv -f -- "$staged_file" "$target_file" || fail "Не удалось заменить $target_file."
}

install_file "$stage/MDA.AppImage" "$appimage" 755
install_file "$stage/mda.png" "$icon_file" 644
install_file "$stage/uninstall.sh" "$uninstaller" 755

# В Exec всегда один аргумент. Проценты удваиваются по Desktop Entry Spec;
# кавычки позволяют домашнему каталогу содержать пробелы.
escaped_exec=$(printf '%s' "$appimage" | sed -e 's/%/%%/g' -e 's/\\/\\\\\\\\/g' -e 's/"/\\\\"/g' -e 's/`/\\\\`/g' -e 's/\$/\\\\$/g')
desktop_new="$desktop_file.new.$$"
if ! cat > "$desktop_new" <<EOF
[Desktop Entry]
Type=Application
Name=MDA
Comment=Загрузка видео и совместный просмотр
Exec="$escaped_exec"
Icon=mda
Categories=AudioVideo;Video;
Terminal=false
StartupNotify=true
X-MDA-Installer=true
EOF
then
    fail 'Не удалось записать ярлык приложения.'
fi
chmod 644 "$desktop_new" || fail 'Не удалось выставить права ярлыка приложения.'
mv -f -- "$desktop_new" "$desktop_file" || fail 'Не удалось создать ярлык приложения.'

# Если автозапуск уже был включён в прежней переносимой копии, сохраняем
# выбор человека, но переводим ярлык на постоянный путь установщика.
autostart_file="$config_home/autostart/mda.desktop"
if [ -f "$autostart_file" ]; then
    mkdir -p -- "$(dirname -- "$autostart_file")"
    autostart_new="$autostart_file.new.$$"
    if ! cp -- "$desktop_file" "$autostart_new" \
        || ! mv -f -- "$autostart_new" "$autostart_file"; then
        fail 'Не удалось обновить ярлык автозапуска.'
    fi
fi

command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$applications_dir" >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t "$data_home/icons/hicolor" >/dev/null 2>&1 || true

# Дочерняя программа не должна наследовать замок установщика: иначе она
# увидит занятую MDA и примет себя за второй экземпляр.
exec 9>&-
exec 8>&-
if [ "$update" -eq 0 ]; then
    show_info "MDA $version установлена. Ярлык добавлен в меню приложений."
fi
if [ "$launch" -eq 1 ]; then
    nohup "$appimage" >/dev/null 2>&1 &
fi
exit 0
