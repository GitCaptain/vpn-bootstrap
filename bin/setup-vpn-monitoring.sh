#!/usr/bin/env bash
set -Eeuo pipefail

if [[ $# -lt 4 || $# -gt 5 ]]; then
    echo "Usage: bash bin/setup-vpn-monitoring.sh VPS SSH_USER SSH_KEY HEALTHCHECKS_JSON [SSH_PORT]" >&2
    exit 2
fi
server="$1" user="$2" key="$3" config="$4" port="${5:-22}"
[[ "$server" =~ ^[a-zA-Z0-9.:-]+$ && "$server" != -* && "$user" =~ ^[a-z_][a-z0-9_-]*$ ]] || exit 2
[[ "$port" =~ ^[0-9]{1,5}$ ]] && (( 10#$port >= 1 && 10#$port <= 65535 )) || exit 2
[[ -r "$key" && -r "$config" ]] || { echo "Missing SSH key or monitoring configuration." >&2; exit 2; }
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
python3 "$root/monitoring/server.py" validate --config "$config"

umask 077
bundle="$(mktemp -d)"
trap 'rm -rf -- "$bundle"' EXIT
install -m 0600 "$root/monitoring/common.py" "$bundle/common.py"
install -m 0600 "$root/monitoring/server.py" "$bundle/server.py"
install -m 0600 "$config" "$bundle/checks.json"
remote=$(cat <<'EOF'
exec sudo -n bash -c 'set -eu; umask 077; bundle=$(mktemp -d); trap "rm -rf -- $bundle" EXIT; tar -xf - -C "$bundle" -- common.py server.py checks.json; python3 "$bundle/server.py" install --config "$bundle/checks.json"'
EOF
)
COPYFILE_DISABLE=1 tar -C "$bundle" -cf - common.py server.py checks.json |
    ssh -T -p "$port" -i "$key" -o BatchMode=yes -o IdentitiesOnly=yes \
        -o StrictHostKeyChecking=yes -o ClearAllForwardings=yes -o ConnectTimeout=10 "$user@$server" "$remote"
