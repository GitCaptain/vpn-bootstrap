#!/usr/bin/env bash
set -Eeuo pipefail

# Local entrypoint: chooses Xray, AmneziaWG preparation, or both.
# Root SSH is disabled only after a verified new vpnadmin SSH login and sudo.
# AmneziaWG's Docker container is installed by the official AmneziaVPN app.
usage() {
    cat <<'EOF'
Usage:
  bash bootstrap.sh --server VPS_HOST --protocol xray|amnezia|both
      [--initial-ssh-user root] [--initial-ssh-private-key PATH]
      [--server-ssh-port 22]
      [--vpnadmin-ssh-private-key ~/.ssh/vpnadmin]
      [--vpnadmin-ssh-public-key ~/.ssh/vpnadmin.pub]
      [--xray-ssh-private-key ~/.ssh/xray]
      [--xray-ssh-public-key ~/.ssh/xray.pub]
      [--amnezia-ssh-private-key ~/.ssh/amnezia]
      [--amnezia-ssh-public-key ~/.ssh/amnezia.pub]
      [--monitoring-config PATH]
      [--block-ru-egress] --confirm-disable-root-ssh

Required:
  --server HOST                  VPS IP address or DNS hostname.
  --protocol SERVICE             xray: install Xray; amnezia: prepare SSH for
                                 official AmneziaVPN; both: do both.
  --confirm-disable-root-ssh     After successful setup, disable ALL root SSH
                                 logins (password and key). Requires tested
                                 non-root Amnezia management and VPS recovery.

SSH bootstrap (connection that already exists BEFORE this script runs):
  --initial-ssh-user USER        Existing VPS SSH administrator (default: root).
  --initial-ssh-private-key FILE Existing admin's SSH private key on THIS
                                 computer. OMIT to use SSH agent or password.
  --server-ssh-port PORT         Existing VPS SSH port (default: 22).

New SSH management accounts (paths to files on THIS computer):
  --vpnadmin-ssh-private-key     Local key used to verify new vpnadmin login.
  --vpnadmin-ssh-public-key      Public key installed for vpnadmin.
  --xray-ssh-private-key         Local key used to verify new xray login.
  --xray-ssh-public-key          Public key installed for xray.
  --amnezia-ssh-private-key      Local key used to verify new amnezia login.
  --amnezia-ssh-public-key       Public key installed for amnezia.
  --block-ru-egress              Reject Russian destination IPs in Xray and
                                 AmneziaWG (requires nftables on the VPS).
  --monitoring-config PATH      Enable VPS monitoring using a private JSON
                                 file of Healthchecks.io or WatchCat Ping URLs.

Notes:
  - Private key files NEVER get copied to the VPS; only public keys do.
  - Defaults for omitted key flags are ~/.ssh/<account> and .pub.
  - 'amnezia' preparation does NOT reinstall an existing AWG container.
  - Existing Docker and AmneziaWG must remain untouched; Xray uses TCP/443.
  - Xray blocks Russian IP ranges and .ru/.su/.рф destinations server-side.
  - A failed installation must NOT disable root SSH.
  - Reruns reuse existing users/keys. Check docs/EXISTING_AMNEZIA_RUNBOOK.md.

Examples:
  # First run with root's EXISTING SSH password (no initial private key):
  bash bootstrap.sh --server 203.0.113.10 --protocol xray \
       --initial-ssh-user root --confirm-disable-root-ssh

  # First run using root's EXISTING private SSH key:
  bash bootstrap.sh --server 203.0.113.10 --protocol xray \
       --initial-ssh-user root --initial-ssh-private-key ~/.ssh/root_vps \
       --confirm-disable-root-ssh
EOF
}
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
SERVER=""
PROTOCOL=""
INITIAL_USER="root"
INITIAL_KEY="-"  # Default: SSH agent or interactive password; no key file required.
PORT="22"
ADMIN_KEY="$HOME/.ssh/vpnadmin"
ADMIN_PUB="$HOME/.ssh/vpnadmin.pub"
XRAY_KEY="$HOME/.ssh/xray"
XRAY_PUB="$HOME/.ssh/xray.pub"
AMNEZIA_KEY="$HOME/.ssh/amnezia"
AMNEZIA_PUB="$HOME/.ssh/amnezia.pub"
CONFIRM_ROOT_LOCKOUT=0
BLOCK_RU_EGRESS=0
MONITORING_CONFIG=""
while (( $# > 0 )); do
    # Fail clearly on missing values instead of reading an unset $2.
    case "$1" in
        --server|--protocol|--initial-ssh-user|--ssh-user|--initial-ssh-private-key|--ssh-key|--server-ssh-port|--ssh-port|--vpnadmin-ssh-private-key|--admin-key|--vpnadmin-ssh-public-key|--admin-pubkey|--xray-ssh-private-key|--xray-key|--xray-ssh-public-key|--xray-pubkey|--amnezia-ssh-private-key|--amnezia-key|--amnezia-ssh-public-key|--amnezia-pubkey|--monitoring-config)
            (( $# >= 2 )) && [[ -n "$2" && "$2" != --* ]] ||
                die "Missing value for $1"
            ;;
    esac
    case "$1" in
        --server) SERVER="$2"; shift 2 ;;
        --protocol) PROTOCOL="$2"; shift 2 ;;
        --initial-ssh-user|--ssh-user) INITIAL_USER="$2"; shift 2 ;;
        --initial-ssh-private-key|--ssh-key) INITIAL_KEY="$2"; shift 2 ;;
        --server-ssh-port|--ssh-port) PORT="$2"; shift 2 ;;
        --vpnadmin-ssh-private-key|--admin-key) ADMIN_KEY="$2"; shift 2 ;;
        --vpnadmin-ssh-public-key|--admin-pubkey) ADMIN_PUB="$2"; shift 2 ;;
        --xray-ssh-private-key|--xray-key) XRAY_KEY="$2"; shift 2 ;;
        --xray-ssh-public-key|--xray-pubkey) XRAY_PUB="$2"; shift 2 ;;
        --amnezia-ssh-private-key|--amnezia-key) AMNEZIA_KEY="$2"; shift 2 ;;
        --amnezia-ssh-public-key|--amnezia-pubkey) AMNEZIA_PUB="$2"; shift 2 ;;
        --block-ru-egress) BLOCK_RU_EGRESS=1; shift ;;
        --monitoring-config) MONITORING_CONFIG="$2"; shift 2 ;;
        --confirm-disable-root-ssh|--confirm-root-ssh-lockout) CONFIRM_ROOT_LOCKOUT=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "Unknown option: $1" ;;
    esac
done
[[ -n "$SERVER" && "$SERVER" =~ ^[a-zA-Z0-9.:-]+$ && "$SERVER" != -* ]] ||
    die "Provide a safe --server address"
[[ "$PROTOCOL" == xray || "$PROTOCOL" == amnezia || "$PROTOCOL" == both ]] ||
    die "--protocol must be xray, amnezia, or both"
[[ "$INITIAL_USER" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] ||
    die "Invalid --ssh-user"
# A previous AmneziaVPN self-hosted connection may still store root SSH
# credentials. Disabling root SSH does not stop AWG packets, but can break
# future Amnezia server management. Require explicit operator confirmation
# that access has been migrated and tested *before any server mutation*.
[[ "$CONFIRM_ROOT_LOCKOUT" -eq 1 ]] ||
    die "Missing --confirm-disable-root-ssh. First verify that existing AmneziaVPN server management works via a non-root SSH user, back up its settings, and review docs/EXISTING_AMNEZIA_RUNBOOK.md"
[[ "$PORT" =~ ^[1-9][0-9]{0,4}$ ]] && (( 10#$PORT <= 65535 )) ||
    die "Invalid SSH port"
for cmd in ssh ssh-keygen awk bash; do
    command -v "$cmd" >/dev/null || die "Missing $cmd"
done
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ "$BLOCK_RU_EGRESS" -eq 1 && ! -r "$SCRIPT_DIR/bin/vpn-ru-egress.py" ]]; then
    die "Missing local script bin/vpn-ru-egress.py"
fi
if [[ -n "$MONITORING_CONFIG" ]]; then
    python3 "$SCRIPT_DIR/monitoring/server.py" validate --config "$MONITORING_CONFIG" ||
        die "Invalid monitoring configuration"
fi
for file in bin/ensure-vpnadmin-remote.sh bin/root-ssh-policy-remote.sh \
            bin/guard-awg-remote.sh; do
    [[ -f "$SCRIPT_DIR/$file" ]] || die "Missing local script $file"
done
check_pubkey() {
    local f="$1" key
    [[ -r "$f" ]] || die "Missing SSH public key: $f"
    ssh-keygen -lf "$f" >/dev/null || die "Invalid SSH public key: $f"
    key="$(awk 'NF{n++;line=$0}END{if(n==1)print line;else exit 1}' "$f")" ||
        die "Expected exactly one public key in $f"
    printf '%s' "$key"
}
ADMIN_PUB_VALUE="$(check_pubkey "$ADMIN_PUB")"
if [[ "$PROTOCOL" == xray || "$PROTOCOL" == both ]]; then
    [[ -r "$XRAY_KEY" ]] || die "Missing Xray SSH private key: $XRAY_KEY"
    [[ -r "$XRAY_PUB" ]] || die "Missing Xray SSH key file: $XRAY_PUB"
    check_pubkey "$XRAY_PUB" >/dev/null
fi
if [[ "$PROTOCOL" == amnezia || "$PROTOCOL" == both ]]; then
    [[ -f "$SCRIPT_DIR/amnezia-setup.sh" ]] ||
        die "Missing amnezia-setup.sh in this checkout"
    [[ -r "$AMNEZIA_KEY" ]] || die "Missing Amnezia SSH private key: $AMNEZIA_KEY"
    check_pubkey "$AMNEZIA_PUB" >/dev/null
fi
[[ -r "$ADMIN_KEY" ]] || die "Missing vpnadmin private key: $ADMIN_KEY"
if [[ "$INITIAL_KEY" != "-" ]]; then
    [[ -r "$INITIAL_KEY" ]] || die "Missing initial admin SSH private key: $INITIAL_KEY"
fi

ssh_common=(-T -p "$PORT" -o StrictHostKeyChecking=ask
            -o ClearAllForwardings=yes -o ControlMaster=no -o ControlPath=none
            -o ConnectTimeout=10)
ssh_using_key() {
    local key="$1" user="$2" cmd="$3"
    shift 3
    if [[ "$key" == "-" ]]; then
        ssh "${ssh_common[@]}" "$user@$SERVER" "$cmd" "$@"
    else
        ssh "${ssh_common[@]}" -i "$key" -o IdentitiesOnly=yes \
            "$user@$SERVER" "$cmd" "$@"
    fi
}
# Always verify a fresh, non-multiplexed SSH connection before considering
# an account ready. BatchMode prevents accidental password fallback.
admin_ready() {
    ssh "${ssh_common[@]}" -o BatchMode=yes -i "$ADMIN_KEY" \
        -o IdentitiesOnly=yes "vpnadmin@$SERVER" \
        'test "$(id -un)" = vpnadmin && sudo -n true' </dev/null >/dev/null 2>&1
}
verify_service_login() {
    local user="$1" key="$2"
    ssh "${ssh_common[@]}" -o BatchMode=yes -i "$key" \
        -o IdentitiesOnly=yes "$user@$SERVER" \
        "test \"\$(id -un)\" = '$user' && sudo -n true" \
        </dev/null >/dev/null 2>&1 ||
        die "Fresh SSH login and sudo failed for $user; root SSH will remain unchanged"
    echo "Verified $user SSH and passwordless sudo."
}
run_remote_admin_script() {
    local script="$1"; shift
    local encoded=""
    printf -v encoded '%q ' "$@"
    ssh "${ssh_common[@]}" -o BatchMode=yes -i "$ADMIN_KEY" \
        -o IdentitiesOnly=yes "vpnadmin@$SERVER" \
        "exec sudo -n bash -s -- $encoded" < "$script"
}
require_ubuntu='. /etc/os-release && [ "${ID:-}" = ubuntu ] && { [ "${VERSION_ID:-}" = 24.04 ] || [ "${VERSION_ID:-}" = 26.04 ]; } || { echo "This checkout requires Ubuntu 24.04 or 26.04 LTS." >&2; exit 1; }; '
if admin_ready; then
    ssh_using_key "$ADMIN_KEY" vpnadmin "${require_ubuntu}true" </dev/null
    echo "Existing vpnadmin SSH account confirmed; skipping initial admin creation."
else
    echo "Provisioning persistent vpnadmin from $INITIAL_USER SSH account."
    printf -v escaped_pub '%q' "$ADMIN_PUB_VALUE"
    remote_cmd="${require_ubuntu}if [ \"\$(id -u)\" -eq 0 ]; then exec bash -s -- $escaped_pub; else exec sudo -n bash -s -- $escaped_pub; fi"
    ssh_using_key "$INITIAL_KEY" "$INITIAL_USER" "$remote_cmd" \
        < "$SCRIPT_DIR/bin/ensure-vpnadmin-remote.sh" ||
        die "Failed to provision vpnadmin; existing SSH access left unchanged"
fi
admin_ready || die "Cannot establish a NEW vpnadmin SSH session with sudo; root SSH not changed"
echo "Verified: vpnadmin key-only SSH and passwordless sudo."

if [[ "$PROTOCOL" == xray || "$PROTOCOL" == both ]]; then
    # Snapshot existing AmneziaWG runtime before Xray provisioning.
    awg_before="$(run_remote_admin_script "$SCRIPT_DIR/bin/guard-awg-remote.sh")"
    echo "Existing AmneziaWG Docker fingerprint captured."
    echo "Installing/checking Xray."
    bash "$SCRIPT_DIR/bin/setup-xray-remote.sh" \
        "$SERVER" vpnadmin "$ADMIN_KEY" "$XRAY_PUB" "$PORT" \
        -- --skip-package-upgrade --no-ssh-hardening --block-ru --no-firewall
    run_remote_admin_script "$SCRIPT_DIR/bin/verify-xray-remote.sh"
    verify_service_login xray "$XRAY_KEY"
    awg_after="$(run_remote_admin_script "$SCRIPT_DIR/bin/guard-awg-remote.sh")"
    if [[ "$awg_before" != NONE && "$awg_before" != "$awg_after" ]]; then
        die "Existing AmneziaWG Docker container changed, restarted or disappeared; stop before SSH hardening and inspect both VPNs."
    fi
    echo "Existing AmneziaWG Docker container identity, start time and published ports unchanged."
fi
if [[ "$PROTOCOL" == amnezia || "$PROTOCOL" == both ]]; then
    echo "Installing/checking separate Amnezia SSH manager."
    AMNEZIA_ADMIN_SSH_KEY="$ADMIN_KEY" \
        bash "$SCRIPT_DIR/amnezia-setup.sh" \
        "$SERVER" vpnadmin "$AMNEZIA_PUB" "$PORT" amnezia
    verify_service_login amnezia "$AMNEZIA_KEY"
    # This checks the SSH preparation only. Official AmneziaVPN still installs
    # or discovers the actual AWG container via its Self-hosted connection.
fi

if [[ "$BLOCK_RU_EGRESS" -eq 1 ]]; then
    echo "Installing the opt-in VPN egress filter."
    remote_filter=$(cat <<'EOF'
exec sudo -n bash -c 'set -eu; umask 077; script=$(mktemp); trap "rm -f -- $script" EXIT; cat > "$script"; python3 "$script" install'
EOF
    )
    ssh_using_key "$ADMIN_KEY" vpnadmin "$remote_filter" < "$SCRIPT_DIR/bin/vpn-ru-egress.py"
fi

if [[ -n "$MONITORING_CONFIG" ]]; then
    bash "$SCRIPT_DIR/bin/setup-vpn-monitoring.sh" "$SERVER" vpnadmin "$ADMIN_KEY" "$MONITORING_CONFIG" "$PORT"
fi

echo "Disabling root SSH (password AND public key), with scheduled recovery."
result="$(run_remote_admin_script "$SCRIPT_DIR/bin/root-ssh-policy-remote.sh" apply)"
case "$result" in
    ALREADY)
        echo "Root SSH already denied by effective sshd policy." ;;
    pending.*)
        # The previous SSH session might still be alive: force a NEW connection.
        admin_ready || die "vpnadmin re-login failed; timed SSH rollback remains armed"
        status="$(run_remote_admin_script "$SCRIPT_DIR/bin/root-ssh-policy-remote.sh" status)"
        [[ "$status" == no ]] ||
            die "root SSH is not disabled; timed SSH rollback remains armed"
        run_remote_admin_script "$SCRIPT_DIR/bin/root-ssh-policy-remote.sh" confirm "$result" ;;
    *) die "Unexpected SSH policy result; investigate pending rollback: $result" ;;
esac
admin_ready || die "Final vpnadmin SSH verification failed"
[[ "$(run_remote_admin_script "$SCRIPT_DIR/bin/root-ssh-policy-remote.sh" status)" == no ]] ||
    die "Final root SSH effective-policy check failed"
echo "Bootstrap complete: root SSH is prohibited; vpnadmin SSH is verified."
if [[ "$PROTOCOL" == amnezia || "$PROTOCOL" == both ]]; then
    echo "Amnezia SSH preparation complete. The official AmneziaVPN client"
    echo "must install/discover the separate AmneziaWG container to finish AWG."
fi
