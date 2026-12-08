#!/usr/bin/env bash
# A streaming standby that copies the primary *through Toxiproxy*, so every WAL byte and every
# flush acknowledgement pays the injected latency (decision log D-040). With the primary's
# synchronous_standby_names = 'standby1', each commit waits one round trip to here.
set -euo pipefail
export PGPASSWORD=flashsale
if [ ! -s "$PGDATA/PG_VERSION" ]; then
  until pg_isready -h toxiproxy -p 15432 -U flashsale -q; do sleep 1; done
  pg_basebackup -d "host=toxiproxy port=15432 user=flashsale application_name=standby1" \
    -D "$PGDATA" -R -X stream -c fast
  chmod 700 "$PGDATA"
fi
# A hot standby must allow at least as many connections as its primary (300, docker-compose.m8.yml).
exec postgres -c hot_standby=on -c max_connections=300
