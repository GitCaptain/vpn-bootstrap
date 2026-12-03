#!/usr/bin/env bash
set -Eeuo pipefail

if [[ $# -lt 2 || $EUID -ne 0 ]]; then
    echo "Usage: run as root with NEW_SNI EXPECTED_CURRENT_SNI [--destination HOST|default] [--block-ru|--no-block-ru] [--add-device NAME]" >&2
    exit 2
fi

valid_host() {
    [[ "$1" =~ ^[[:alnum:]][[:alnum:].-]*[[:alnum:]]$ && "$1" == *.* &&
       ${#1} -le 253 && "$1" != *..* ]]
}

target="$1"
expected="$2"
shift 2
block_ru=""
device=""
destination=""
while (( $# )); do
    case "$1" in
        --block-ru) block_ru=true; shift ;;
        --no-block-ru) block_ru=false; shift ;;
        --destination)
            if [[ "${2:-}" != default ]] && ! valid_host "${2:-}"; then
                echo "ERROR: provide a destination hostname, IPv4 address, or default." >&2
                exit 2
            fi
            destination="$2"
            shift 2
            ;;
        --add-device)
            if [[ ! "${2:-}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
                echo "ERROR: provide a valid device name." >&2
                exit 2
            fi
            device="$2"
            shift 2
            ;;
        *) echo "ERROR: unknown Xray update option." >&2; exit 2 ;;
    esac
done
if ! valid_host "$target"; then
    echo "ERROR: provide a REALITY hostname without a port." >&2
    exit 2
fi

vpn_root=/opt/vpn-stack
state="$vpn_root/state.json"
users="$vpn_root/users.json"
renderer=/usr/local/libexec/vpn-render-xray
[[ -f "$state" && -f "$users" && -x "$renderer" ]] ||
    { echo "ERROR: existing Xray installation required." >&2; exit 1; }

exec 9>"$vpn_root/.lock"
flock -x 9
export VPN_LOCK_HELD=1
current="$(jq -er '.reality_target | strings' "$state")"
current_destination="$(jq -r '.reality_destination // empty' "$state")"
current_block_ru="$(jq -r '.block_ru' "$state")"
block_ru="${block_ru:-$current_block_ru}"
if [[ "$destination" == default ]]; then
    destination=""
elif [[ -z "$destination" && "$current" == "$target" ]]; then
    destination="$current_destination"
fi
if [[ "$block_ru" != true && "$block_ru" != false ]]; then
    echo "ERROR: invalid RU blocking state." >&2
    exit 1
fi
jq -e '.users | type == "array"' "$users" >/dev/null
add_device=0
if [[ -n "$device" ]] &&
   ! jq -e --arg name "$device" 'any(.users[]; .name == $name)' "$users" >/dev/null; then
    add_device=1
fi
if [[ "$current" == "$target" && "$current_destination" == "$destination" &&
      "$current_block_ru" == "$block_ru" && "$add_device" -eq 0 ]]; then
    echo "Xray state already matches."
    exit 0
fi
if [[ "$current" != "$expected" ]]; then
    echo "ERROR: existing REALITY target differs from the expected value." >&2
    exit 1
fi

# The renderer validates the new config and rolls back its deployment on failure.
# Keep the previous state until it returns successfully.
work_dir="$(mktemp -d "$vpn_root/.target-change.XXXXXX")"
pending=0
replace_renderer() {
    local staged
    staged="$(mktemp "$renderer.XXXXXX")" || return
    if ! cp -p "$1" "$staged" || ! mv -f "$staged" "$renderer"; then
        rm -f "$staged"
        return 1
    fi
}

cleanup() {
    local rc=$?
    trap - EXIT
    if (( pending )); then
        local restore_failed=0
        mv -f "$work_dir/previous" "$state" || restore_failed=1
        if [[ -f "$work_dir/renderer.previous" ]]; then
            replace_renderer "$work_dir/renderer.previous" || restore_failed=1
        fi
        if (( add_device )); then
            mv -f "$work_dir/users.previous" "$users" || restore_failed=1
        fi
        if (( restore_failed )); then
            echo "ERROR: could not restore all Xray state from $work_dir." >&2
            exit 1
        fi
    fi
    rm -rf -- "$work_dir"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cp -p "$state" "$work_dir/previous"
jq --arg target "$target" --arg destination "$destination" --argjson block_ru "$block_ru" '
    .reality_target = $target | .block_ru = $block_ru |
    if $destination == "" then del(.reality_destination) else .reality_destination = $destination end
' "$state" > "$work_dir/state"
chmod 0600 "$work_dir/state"
if [[ -n "$destination" ]] && ! grep -Fq '$state[0].reality_destination' "$renderer"; then
    # Existing installations may have a renderer that uses the SNI for both fields.
    legacy='target:($target + ":443"),'
    if [[ "$(grep -Fc "$legacy" "$renderer")" != 1 ]]; then
        echo "ERROR: cannot update the installed Xray renderer safely." >&2
        exit 1
    fi
    cp -p "$renderer" "$work_dir/renderer.previous"
    sed 's/target:(\$target + ":443"),/target:((\$state[0].reality_destination \/\/ \$target) + ":443"),/' \
        "$renderer" > "$work_dir/renderer"
    grep -Fq '$state[0].reality_destination' "$work_dir/renderer"
    chmod 0755 "$work_dir/renderer"
    bash -n "$work_dir/renderer"
fi
if (( add_device )); then
    cp -p "$users" "$work_dir/users.previous"
    device_id="$(cat /proc/sys/kernel/random/uuid)"
    short_id="$(openssl rand -hex 8)"
    printf '%s\n' "$device_id" "$short_id" |
        jq -Rn --arg name "$device" --slurpfile db "$users" '
            input as $uuid | input as $sid |
            $db[0] | .users += [{name:$name,uuid:$uuid,sid:$sid}]
        ' > "$work_dir/users"
    chmod 0600 "$work_dir/users"
fi
pending=1
if [[ -f "$work_dir/renderer" ]]; then
    replace_renderer "$work_dir/renderer"
fi
mv -f "$work_dir/state" "$state"
if (( add_device )); then
    mv -f "$work_dir/users" "$users"
fi
if ! "$renderer" > "$work_dir/render.log" 2>&1; then
    echo "ERROR: Xray update failed. Restoring previous state." >&2
    exit 1
fi
pending=0
echo "Applied REALITY SNI $target and destination ${destination:-$target}:443 with RU blocking set to $block_ru."
if (( add_device )); then
    echo "Created Xray device $device."
fi
if [[ "$current" != "$target" ]]; then
    echo "Regenerate the Xray client profiles."
fi
