#!/bin/sh
# Checks the WireGuard file of the VPN proxy mode (docs/vpn.md) and writes the
# copy that wireproxy reads.
#
#   render.sh          Helm chart, init container vpn-config: checks
#                      $VPN_WIREGUARD_FILE and writes $VPN_WIREPROXY_FILE, with
#                      "CheckAlive = $CHECK_ALIVE" and "CheckAliveInterval =
#                      $CHECK_ALIVE_INTERVAL" added to its [Interface] section
#                      unless CHECK_ALIVE is empty or the file has its own
#                      CheckAlive.
#   render.sh --check  docker-compose.vpn-proxy.yml, service vpn-check: only the
#                      checks (wireproxy reads the file itself).
#
# The file needs [Interface] with PrivateKey and DNS, and [Peer] with Endpoint:
# without a DNS line wireproxy would resolve names outside the tunnel.
set -eu
umask 077
src=${VPN_WIREGUARD_FILE:-/etc/wireguard/wg0.conf}
dst=${VPN_WIREPROXY_FILE:-/run/wireproxy/wg0.conf}
check_only=false
if [ "${1:-}" = "--check" ]; then
  check_only=true
fi
fail() {
  echo "vpn-config: $*" >&2
  exit 1
}
# 0 when the file has a line matching the (lowercase, no blanks) pattern.
has() {
  tr -d ' \t\r' < "$src" | tr '[:upper:]' '[:lower:]' | grep -q "$1"
}
[ -s "$src" ] || fail "$src is missing or empty: check the key vpn.proxy.key of the Secret (Compose: VPN_WIREGUARD_CONF)"
[ -r "$src" ] || fail "$src is not readable by uid $(id -u)"
has '^\[interface\]$' || fail "the WireGuard file has no [Interface] section"
has '^\[peer\]$' || fail "the WireGuard file has no [Peer] section"
has '^privatekey=.' || fail "the WireGuard file has no PrivateKey"
has '^endpoint=.' || fail "the WireGuard file has no Endpoint in [Peer]"
has '^dns=.' || fail "the WireGuard file has no DNS line: wireproxy resolves names through the tunnel with it, and outside the tunnel without it"
if [ "$check_only" = true ]; then
  echo "vpn-config: the WireGuard file is complete"
  exit 0
fi
if has '^checkalive='; then
  cat "$src" > "$dst"
  check="the CheckAlive of the file"
elif [ -n "${CHECK_ALIVE:-}" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    printf '%s\n' "$line"
    if [ "$(printf '%s' "$line" | tr -d ' \t\r' | tr '[:upper:]' '[:lower:]')" = "[interface]" ]; then
      printf 'CheckAlive = %s\nCheckAliveInterval = %s\n' "$CHECK_ALIVE" "${CHECK_ALIVE_INTERVAL:-10}"
    fi
  done < "$src" > "$dst"
  check="CheckAlive = $CHECK_ALIVE"
else
  cat "$src" > "$dst"
  check="no CheckAlive"
fi
echo "vpn-config: wireproxy configuration ready ($check)"
