#!/usr/bin/env bash
# setup-postgres-reader.sh - let Grafana (grafana-flows) read the fleet_monitoring
# Postgres as the read-only role fleet_grafana. Run as root; install.sh calls it.
# Idempotent: re-running changes nothing unless something is missing.
#
#   1. Password file $PWFILE (generated once, never printed), mounted into the
#      Grafana container as /run/secrets/grafana-pg-password.
#   2. fleet_grafana: LOGIN + that password. The role itself, its grants and the
#      grafana_ue view come from fleet_monitoring's db/cellwatch_power.sql.
#   3. Postgres also listens on the graylog_graylog Docker bridge gateway, which is
#      how the Grafana container reaches the host. pg_hba admits only fleet_grafana,
#      only to fleet_monitoring, only from that Docker subnet, with a password.
#      Postgres starts after Docker (systemd drop-in) so the bridge address exists.
#   4. ufw rule for the same (ufw is not active on fleet-mon today; kept in step).
#
# Postgres is restarted only when its listen address has to change (a few seconds;
# the fleet services reconnect on their next cycle).
set -euo pipefail

PWFILE=${PWFILE:-/srv/akvorado/grafana-pg-password.txt}
OWNER=${OWNER:-yancoal}
DB=fleet_monitoring
ROLE=fleet_grafana
NET=graylog_graylog
PGVER=16
CONF_DIR=/etc/postgresql/$PGVER/main
LISTEN_CONF=$CONF_DIR/conf.d/50-grafana-reader.conf
HBA=$CONF_DIR/pg_hba.conf
UNIT=postgresql@$PGVER-main.service

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
psql_q() { sudo -u postgres psql -X -v ON_ERROR_STOP=1 -qAt "$@"; }

# --- Docker bridge Grafana reaches the host through
GW=$(docker network inspect "$NET" -f '{{(index .IPAM.Config 0).Gateway}}')
SUBNET=$(docker network inspect "$NET" -f '{{(index .IPAM.Config 0).Subnet}}')
[[ $GW =~ ^[0-9.]+$ && $SUBNET =~ ^[0-9.]+/[0-9]+$ ]] || { echo "can't read $NET gateway/subnet" >&2; exit 1; }
echo "Grafana -> Postgres via $GW (Docker network $NET, $SUBNET)"

# --- 1. password file
if [[ ! -s $PWFILE ]]; then
  umask 077
  python3 -c 'import secrets,string;a=string.ascii_letters+string.digits;print("".join(secrets.choice(a) for _ in range(32)))' > "$PWFILE"
  echo "generated $PWFILE"
fi
# Grafana runs as uid 472, gid 0: group-readable by root, owned by $OWNER (same as the admin password).
chown "$OWNER:root" "$PWFILE"; chmod 640 "$PWFILE"

# --- 2. role
if [[ $(psql_q -d "$DB" -c "SELECT to_regclass('public.cellwatch_power') IS NOT NULL") != t ]]; then
  echo "fleet_monitoring has no cellwatch_power table yet: in /opt/fleet-monitor run" >&2
  echo "  sudo -u postgres psql -d $DB -v ON_ERROR_STOP=1 -f db/cellwatch_power.sql   (then re-run this)" >&2
  exit 1
fi
# The statement goes in on stdin, so the password is never on a command line.
python3 -c '
import sys
pw = open(sys.argv[1]).read().strip()
print("ALTER ROLE %s LOGIN PASSWORD \x27%s\x27;" % (sys.argv[2], pw.replace("\x27", "\x27\x27")))
' "$PWFILE" "$ROLE" | sudo -u postgres psql -X -v ON_ERROR_STOP=1 -q -d "$DB"
echo "role $ROLE: login enabled, password set"

# --- 3. listen + pg_hba + start order
restart=no
want="listen_addresses = 'localhost,$GW'   # + Docker bridge for Grafana (akvorado/grafana/setup-postgres-reader.sh)"
if [[ "$(cat "$LISTEN_CONF" 2>/dev/null)" != "$want" ]]; then
  current=$(psql_q -c "SHOW listen_addresses")
  [[ $current == localhost || $current == "localhost,$GW" ]] || {
    echo "listen_addresses is '$current' (set elsewhere?) - not changing it; add $GW by hand" >&2; exit 1; }
  echo "$want" > "$LISTEN_CONF"
  chown postgres:postgres "$LISTEN_CONF"
  [[ $current == "localhost,$GW" ]] || restart=yes
  echo "wrote $LISTEN_CONF"
fi
hba="host    $DB    $ROLE    $SUBNET    scram-sha-256"
if ! grep -qxF "$hba" "$HBA"; then
  printf '\n# Grafana (Akvorado grafana-flows container), read-only\n%s\n' "$hba" >> "$HBA"
  echo "added to $HBA: $hba"
fi
mkdir -p "/etc/systemd/system/$UNIT.d"
dropin="/etc/systemd/system/$UNIT.d/after-docker.conf"
if [[ ! -f $dropin ]]; then
  printf '[Unit]\n# Listens on a Docker bridge address (Grafana): start once Docker has created it.\nAfter=docker.service\n' > "$dropin"
  systemctl daemon-reload
  echo "wrote $dropin"
fi
if [[ $restart == yes ]]; then
  echo "restarting $UNIT (listen address change)"
  systemctl restart "$UNIT"
else
  systemctl reload "$UNIT"
fi
psql_q -c "SHOW listen_addresses"

# --- 4. ufw (inactive today; harmless either way)
ufw allow from "$SUBNET" to "$GW" port 5432 proto tcp comment 'grafana -> fleet_monitoring postgres' >/dev/null
echo "ufw: allowed $SUBNET -> $GW:5432"

# --- check: the role's password and grants, over localhost. (From the host itself the
# connection to $GW comes from the host's own address, which pg_hba rightly refuses; the
# Docker path is checked through Grafana: grafana/test_dashboards.py fleet-power.)
PGPASSWORD=$(cat "$PWFILE") psql -X -qAt -h localhost -U "$ROLE" -d "$DB" \
  -c "SELECT 'reader OK: ' || count(*) || ' power rows in the last hour' FROM cellwatch_power WHERE time > now() - interval '1 hour'"
