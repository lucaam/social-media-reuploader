#!/bin/sh
# Starts gluetun in the VPN full mode (docs/vpn.md): the command of the "vpn"
# container of the Helm chart and the entrypoint of docker-compose.vpn-full.yml.
#
# 1. Removes the routing rules (table 51820) that a previous gluetun of the
#    same network namespace left behind, which would stop the new one with
#    "adding IPv4 rule ... file exists" (gluetun wiki, "Kubernetes"). Done
#    before gluetun starts, so it never touches the rules of a running one.
# 2. Locks every route of gluetun's control server (127.0.0.1:8000, which the
#    bot container can reach) with a random API key that is never stored nor
#    printed: nobody needs the control server, so nobody can use it. The
#    probes (gluetun-entrypoint healthcheck) use the health server instead.
set -eu
while ip rule del table 51820 2>/dev/null; do :; done
while ip -6 rule del table 51820 2>/dev/null; do :; done
key=$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 32)
if [ "${#key}" -ne 32 ]; then
  echo "vpn: cannot generate the key of the control server" >&2
  exit 1
fi
HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE=$(printf '{"auth":"apikey","apikey":"%s"}' "$key")
export HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE
unset key
exec /gluetun-entrypoint "$@"
