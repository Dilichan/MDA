#!/usr/bin/env bash
# Адресные проверки исходников на Steam Deck без доступа к рабочему профилю MDA.
set -euo pipefail

gui_check=no
if [[ "${1:-}" == --gui ]]; then
    gui_check=yes
    shift
fi

if [[ -f CLAUDE.md && -d tests ]]; then
    repo_root="$(pwd -P)"
else
    repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
fi
cd "$repo_root"

if [[ -x .venv/bin/python ]]; then
    python_cmd="$repo_root/.venv/bin/python"
else
    python_cmd="$(command -v python3)"
fi

check_parent="${TMPDIR:-/tmp}/mda-deck-check-$UID"
if [[ "$check_parent" != /* ]]; then
    printf 'TMPDIR должен быть абсолютным путём\n' >&2
    exit 2
fi
if [[ -e "$check_parent" || -L "$check_parent" ]]; then
    if [[ ! -d "$check_parent" || -L "$check_parent" ||
          "$(stat -c %u -- "$check_parent")" != "$UID" ||
          "$(stat -c %a -- "$check_parent")" != 700 ]]; then
        printf 'Недопустимый каталог проверок: %s\n' "$check_parent" >&2
        exit 2
    fi
else
    mkdir -m 700 -- "$check_parent"
fi
check_parent="$(realpath -e -- "$check_parent")"

remove_owned_run() {
    local candidate="$1" current="$2" name magic owner marked_name pid started actual probe_fd
    local child_pid child_start child_actual child_state process_path process_table
    local process_attempt mount_status entry
    name="$(basename -- "$candidate")"
    if [[ "$(dirname -- "$candidate")" != "$check_parent" ||
          ! "$name" =~ ^run\.[a-zA-Z0-9]{8}$ ||
          ! -d "$candidate" || -L "$candidate" ||
          "$(realpath -e -- "$candidate")" != "$candidate" ||
          "$(stat -c %u -- "$candidate")" != "$UID" ||
          "$(stat -c %a -- "$candidate")" != 700 ||
          ! -f "$candidate/.owner" || -L "$candidate/.owner" ||
          ! -f "$candidate/.lease" || -L "$candidate/.lease" ]]; then
        printf 'Временный каталог оставлен: владелец не подтверждён: %s\n' "$candidate" >&2
        return
    fi
    read -r magic owner marked_name pid started < "$candidate/.owner" || :
    if [[ "$magic" != MDA_DECK_CHECK_V1 || "$owner" != "$UID" ||
          "$marked_name" != "$name" || ! "$pid" =~ ^[0-9]+$ ||
          ! "$started" =~ ^[0-9]+$ ]]; then
        printf 'Временный каталог оставлен: marker не подтверждён: %s\n' "$candidate" >&2
        return
    fi
    if [[ "$current" != yes && -e "/proc/$pid" ]]; then
        if [[ ! -r "/proc/$pid/stat" ]]; then
            printf 'Временный каталог оставлен: процесс нельзя проверить: %s\n' "$candidate" >&2
            return
        fi
        actual="$(awk '{print $22}' "/proc/$pid/stat" 2>/dev/null)" || return
        if [[ "$actual" == "$started" ]]; then
            return
        fi
    fi
    if [[ -e "$candidate/.child" ]]; then
        if [[ ! -f "$candidate/.child" || -L "$candidate/.child" ]]; then
            return
        fi
        read -r child_pid child_start < "$candidate/.child" || :
        if [[ ! "$child_pid" =~ ^[0-9]+$ || ! "$child_start" =~ ^[0-9]+$ ]]; then
            return
        fi
        if [[ -e "/proc/$child_pid" ]]; then
            read -r child_state child_actual < <(awk '{print $3,$22}' "/proc/$child_pid/stat" 2>/dev/null) || return
            if [[ "$child_actual" == "$child_start" && "$child_state" != Z ]]; then
                return
            fi
        fi
        # The direct pytest PID is also its session/group ID under setsid.
        # A grandchild may survive after pytest exits and clear its env.
        process_table=''
        for process_attempt in {1..3}; do
            if process_table="$(setsid ps -eo uid=,sid=,pgid=)"; then
                break
            fi
            sleep 0.1 || :
        done
        [[ -n "$process_table" ]] || return
        if awk -v uid="$UID" -v sid="$child_pid" \
            '$1 == uid && ($2 == sid || $3 == sid) {found=1} END {exit !found}' \
            <<< "$process_table"; then
            return
        fi
    fi
    # Python and its descendants inherit this exact run marker. Leave the
    # directory while any of them is still alive, even if their shell died.
    for process_path in /proc/[0-9]*; do
        [[ "${process_path##*/}" == "$$" ]] && continue
        [[ -r "$process_path/environ" ]] || continue
        while IFS= read -r -d '' entry; do
            [[ "$entry" == "MDA_TEST_RUN_ROOT=$candidate" ]] && return
        done 2>/dev/null < "$process_path/environ" || :
    done
    exec {probe_fd}<>"$candidate/.lease" || return
    if ! flock -n "$probe_fd"; then
        exec {probe_fd}>&-
        return
    fi
    mount_status=0
    setsid mountpoint -q -- "$candidate" || mount_status=$?
    if [[ "$mount_status" == 0 ]]; then
        printf 'Временный каталог оставлен: точка монтирования: %s\n' "$candidate" >&2
        exec {probe_fd}>&-
        return
    fi
    if [[ "$mount_status" != 32 ]]; then
        exec {probe_fd}>&-
        return
    fi
    setsid rm -rf --one-file-system -- "$candidate"
    exec {probe_fd}>&-
}

for old in "$check_parent"/run.*; do
    [[ -e "$old" || -L "$old" ]] || continue
    remove_owned_run "$old" no
done

check_root="$(mktemp -d "$check_parent/run.XXXXXXXX")"
child_pid=''
child_start=''
lease_fd=''
cleanup() {
    local status=$?
    local actual='' group='' state='' attempt
    # A second TERM may arrive while EXIT cleanup is scanning processes.
    # Finish the bounded cleanup before honouring the original exit status.
    trap '' EXIT INT TERM HUP
    if [[ -n "$child_pid" ]]; then
        if [[ -r "/proc/$child_pid/stat" ]]; then
            read -r state actual < <(awk '{print $3,$22}' "/proc/$child_pid/stat" 2>/dev/null) || :
            group="$(ps -o pgid= -p "$child_pid" 2>/dev/null | tr -d ' ')" || :
            if [[ "$actual" == "$child_start" && "$group" == "$child_pid" ]]; then
                kill -TERM -- "-$child_pid" 2>/dev/null || :
                # The supervisor owns detached descendants too. Give its
                # TERM(3s)+KILL(3s) cleanup room to finish before killing
                # the owner itself; usual cleanup returns immediately.
                for attempt in {1..80}; do
                    if ! read -r state actual < <(awk '{print $3,$22}' "/proc/$child_pid/stat" 2>/dev/null); then
                        state=''
                        actual=''
                        break
                    fi
                    [[ "$state" == Z || "$actual" != "$child_start" ]] && break
                    sleep 0.1
                done
                if [[ "$state" != Z && "$actual" == "$child_start" ]]; then
                    group="$(ps -o pgid= -p "$child_pid" 2>/dev/null | tr -d ' ')" || :
                    if [[ "$group" == "$child_pid" ]]; then
                        kill -KILL -- "-$child_pid" 2>/dev/null || :
                        for attempt in {1..30}; do
                            if ! read -r state actual < <(awk '{print $3,$22}' "/proc/$child_pid/stat" 2>/dev/null); then
                                state=''
                                break
                            fi
                            [[ "$state" == Z || "$actual" != "$child_start" ]] && break
                            sleep 0.1
                        done
                    fi
                fi
            fi
        fi
        if [[ ! -r "/proc/$child_pid/stat" || "$state" == Z ]]; then
            wait "$child_pid" 2>/dev/null || :
        fi
    fi
    if [[ -n "$lease_fd" ]]; then
        flock -u "$lease_fd" || :
        exec {lease_fd}>&-
    fi
    remove_owned_run "$check_root" yes
    rmdir -- "$check_parent" 2>/dev/null || :
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
owner_start="$(awk '{print $22}' "/proc/$$/stat")"
printf 'MDA_DECK_CHECK_V1 %s %s %s %s\n' \
    "$UID" "$(basename -- "$check_root")" "$$" "$owner_start" > "$check_root/.owner"
exec {lease_fd}>"$check_root/.lease"
flock -n "$lease_fd"
mkdir -m 700 "$check_root/home" "$check_root/runtime" "$check_root/data" \
    "$check_root/config" "$check_root/cache" "$check_root/install" "$check_root/temp"
export HOME="$check_root/home"
export XDG_RUNTIME_DIR="$check_root/runtime"
export XDG_DATA_HOME="$check_root/data"
export XDG_CONFIG_HOME="$check_root/config"
export XDG_CACHE_HOME="$check_root/cache"
export MDA_INSTALL_ROOT="$check_root/install"
export TMPDIR="$check_root/temp"
export TEMP="$check_root/temp"
export TMP="$check_root/temp"
export MDA_TEST_RUN_ROOT="$check_root"
session_helper="$repo_root/scripts/deck_check_session.py"
if [[ -v MDA_TEST_SESSION_HELPER_B64 ]]; then
    session_helper="$check_root/session.py"
    if ! printf '%s' "$MDA_TEST_SESSION_HELPER_B64" | base64 --decode > "$session_helper" ||
            [[ ! -s "$session_helper" ]]; then
        printf 'Некорректный или пустой supervisor проверок\n' >&2
        exit 2
    fi
    # Проверяемым процессам текст supervisor не нужен.
    unset MDA_TEST_SESSION_HELPER_B64
elif [[ ! -s "$session_helper" || -L "$session_helper" ]]; then
    printf 'Supervisor проверок не найден: %s\n' "$session_helper" >&2
    exit 2
fi
if [[ "$gui_check" == yes ]]; then
    # Only the X11 cookie is read from the real session. All application
    # state and runtime sockets remain inside check_root.
    session_env="$(XDG_RUNTIME_DIR="/run/user/$UID" systemctl --user show-environment)"
    gui_display=''
    gui_xauthority=''
    while IFS='=' read -r key value; do
        case "$key" in
            DISPLAY) gui_display="$value" ;;
            XAUTHORITY) gui_xauthority="$value" ;;
        esac
    done <<< "$session_env"
    if [[ ! "$gui_display" =~ ^:[0-9]+(\.[0-9]+)?$ ||
          "$gui_xauthority" != "/run/user/$UID/"* ||
          ! -f "$gui_xauthority" || -L "$gui_xauthority" ||
          "$(stat -c %u -- "$gui_xauthority")" != "$UID" ]]; then
        printf 'GUI-сеанс Deck не подтверждён; проверка не запущена\n' >&2
        exit 2
    fi
    export DISPLAY="$gui_display"
    export XAUTHORITY="$gui_xauthority"
    export QT_QPA_PLATFORM=xcb
    export MDA_DECK_GUI_CHECK=1
    unset WAYLAND_DISPLAY
    # Source checks may need the bundled libmpv. Expose only a verified,
    # readable AppImage mount to the test; the test selects its own process
    # environment, so no library path leaks into the user's session.
    for gui_mount in /tmp/.mount_MDA.*; do
        gui_lib_dir="$gui_mount/usr/lib/mda/_internal"
        if [[ -d "$gui_mount" && ! -L "$gui_mount" &&
              -d "$gui_lib_dir" && ! -L "$gui_lib_dir" &&
              -f "$gui_lib_dir/libmpv.so.2" && ! -L "$gui_lib_dir/libmpv.so.2" ]] &&
                mountpoint -q -- "$gui_mount" &&
                sha256sum "$gui_lib_dir/libmpv.so.2" >/dev/null 2>&1; then
            export MDA_TEST_LIBMPV_DIR="$gui_lib_dir"
            break
        fi
    done
else
    export QT_QPA_PLATFORM=offscreen
fi

if (( $# )); then
    test_files=("$@")
else
    test_files=(
        tests/unit/test_room_client.py
        tests/unit/test_local_api_bridge.py
        tests/unit/test_linux_installer.py
    )
fi

# Отдельные процессы не смешивают QCoreApplication и QGuiApplication.
for test_file in "${test_files[@]}"; do
    if [[ ! "$test_file" =~ ^tests/(unit|integration|manual|regression)/[a-zA-Z0-9_./-]+\.py$ ||
          "$test_file" == *../* ]]; then
        printf 'Недопустимый путь теста: %s\n' "$test_file" >&2
        exit 2
    fi
    printf '== %s ==\n' "$test_file"
    pytest_args=(-q)
    if [[ "$gui_check" == yes ]]; then
        pytest_args+=(-s)
    fi
    # The supervisor remains the session leader after pytest exits. It
    # closes surviving descendants before relinquishing that identity.
    setsid "$python_cmd" "$session_helper" \
        "$python_cmd" -m pytest -p no:cacheprovider --basetemp "$check_root/pytest" "${pytest_args[@]}" "$test_file" &
    child_pid=$!
    child_start="$(awk '{print $22}' "/proc/$child_pid/stat" 2>/dev/null)" || child_start=0
    printf '%s %s\n' "$child_pid" "$child_start" > "$check_root/.child"
    if wait "$child_pid"; then
        child_pid=''
    else
        exit $?
    fi
done
