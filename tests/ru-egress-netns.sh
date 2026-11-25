#!/usr/bin/env bash
set -Eeuo pipefail

# Run as root inside a throwaway mount and network namespace.
if [[ ${1:-} != --isolated ]]; then
    exec unshare --mount --net --propagation private bash "$0" --isolated
fi
cd "$(dirname "$0")/.."
mount -t tmpfs -o mode=0755 tmpfs /run
ip netns add vpn_client
ip netns add vpn_wan
sysctl -q -w net.ipv6.conf.default.accept_dad=0
ip netns exec vpn_client sysctl -q -w net.ipv6.conf.default.accept_dad=0
ip netns exec vpn_wan sysctl -q -w net.ipv6.conf.default.accept_dad=0
ip link add awg0 type veth peer name tunnel netns vpn_client
ip link add uplink type veth peer name edge netns vpn_wan
ip link set lo up
ip link set awg0 up
ip link set uplink up
ip addr add 192.0.2.1/24 dev awg0
ip addr add 198.51.100.1/24 dev uplink
ip -6 addr add 2001:db8:1::1/64 dev awg0 nodad
ip -6 addr add 2001:db8:2::1/64 dev uplink nodad
ip netns exec vpn_client ip link set tunnel up
ip netns exec vpn_client ip addr add 192.0.2.2/24 dev tunnel
ip netns exec vpn_client ip -6 addr add 2001:db8:1::2/64 dev tunnel nodad
ip netns exec vpn_client ip route add default via 192.0.2.1
ip netns exec vpn_client ip -6 route add default via 2001:db8:1::1
ip netns exec vpn_wan ip link set edge up
ip netns exec vpn_wan ip addr add 198.51.100.2/24 dev edge
ip netns exec vpn_wan ip -6 addr add 2001:db8:2::2/64 dev edge nodad
ip netns exec vpn_wan ip addr add 77.88.55.88/32 dev edge
ip netns exec vpn_wan ip -6 addr add 2a02:6b8::1/128 dev edge nodad
ip netns exec vpn_wan ip route add 192.0.2.0/24 via 198.51.100.1
ip netns exec vpn_wan ip -6 route add 2001:db8:1::/64 via 2001:db8:2::1
ip route add 77.88.55.88/32 via 198.51.100.2
ip -6 route add 2a02:6b8::1/128 via 2001:db8:2::2
sysctl -q -w net.ipv4.ip_forward=1 net.ipv6.conf.all.forwarding=1
nft add table inet unrelated

apply_filter() {
    PYTHONDONTWRITEBYTECODE=1 python3 - "$1" <<'PY' | nft -f -
import runpy
import sys
policy = runpy.run_path('bin/vpn-ru-egress.py')
hook = sys.argv[1]
selector = 'oifname != "lo" ct direction original' if hook == 'output' else 'iifname { "awg*", "wg*" }'
target = policy['Target']('fixture', '/proc/self/ns/net', hook, selector)
print(policy['render'](target, {4: ['77.88.55.88/32'], 6: ['2a02:6b8::1/128']})[0])
PY
}
expect_block() {
    if "$@" >/dev/null 2>&1; then
        echo "Expected the VPN egress policy to block this probe" >&2
        exit 1
    fi
}
client_ping() { ip netns exec vpn_client ping -n -q -c1 -W1 "$@"; }

client_ping -4 77.88.55.88
client_ping -6 2a02:6b8::1
apply_filter forward
expect_block client_ping -4 77.88.55.88
expect_block client_ping -6 2a02:6b8::1
client_ping -4 198.51.100.2 >/dev/null
client_ping -6 2001:db8:2::2 >/dev/null
# Replace an existing table and exercise locally originated Xray traffic.
apply_filter output
expect_block ping -4 -n -q -c1 -W1 77.88.55.88
expect_block ping -6 -n -q -c1 -W1 2a02:6b8::1
ping -4 -n -q -c1 -W1 198.51.100.2 >/dev/null
ping -6 -n -q -c1 -W1 2001:db8:2::2 >/dev/null
# Inbound flows from a Russian address must still receive replies.
ip netns exec vpn_wan ping -4 -n -q -c1 -W1 -I 77.88.55.88 198.51.100.1 >/dev/null
ip netns exec vpn_wan ping -6 -n -q -c1 -W1 -I 2a02:6b8::1 2001:db8:2::1 >/dev/null
nft list table inet unrelated >/dev/null
nft delete table inet vpn_bootstrap_ru
ping -4 -n -q -c1 -W1 77.88.55.88 >/dev/null
echo "VPN egress policy: forwarded/originated IPv4 and IPv6, inbound replies and removal passed."
