# Shared helpers for M8 (docs/04-validation-plan.md). Source it: `. loadtest/m8_env.sh`.
export COMPOSE_FILE=docker-compose.yml:docker-compose.m8.yml
export COMPOSE_PROFILES=${COMPOSE_PROFILES:-standby}
NET=flash-sale-engine_default
PSQL() { docker compose exec -T postgres psql -qAtU flashsale "$@"; }

# Commit latency (D-040): $1 = round trip in ms added to the standby link; "off" = no sync standby.
set_commit_latency() {
  curl -s -XDELETE localhost:8474/proxies/pg/toxics/delay >/dev/null
  if [ "$1" = off ]; then
    PSQL -c "ALTER SYSTEM SET synchronous_standby_names = ''" -c "select pg_reload_conf()" >/dev/null
    return
  fi
  if [ "$1" != 0 ]; then
    curl -s -XPOST localhost:8474/proxies/pg/toxics \
      -d "{\"name\":\"delay\",\"type\":\"latency\",\"stream\":\"downstream\",\"attributes\":{\"latency\":$1}}" >/dev/null
  fi
  PSQL -c "ALTER SYSTEM SET synchronous_standby_names = 'standby1'" -c "select pg_reload_conf()" >/dev/null
  sleep 1
  [ "$(PSQL -c "select sync_state from pg_stat_replication where application_name='standby1' and state='streaming'")" = sync ] \
    || { echo "standby is not synchronous" >&2; return 1; }
}

# The real commit cost, measured: average latency of a one-row INSERT ... COMMIT, single client.
measure_commit_ms() {
  PSQL -c "CREATE TABLE IF NOT EXISTS public.m8_ping (id bigserial primary key, at timestamptz default now())"
  docker run --rm --network $NET --cpuset-cpus=4-5 -e PGPASSWORD=flashsale postgres:18 \
    sh -c 'echo "INSERT INTO m8_ping DEFAULT VALUES;" > /tmp/p.sql; pgbench -h postgres -U flashsale -n -T 5 -c 1 -f /tmp/p.sql flashsale' \
    2>&1 | awk '/^latency average/ {print $4}'
}

# Wait for a real HTTP 200. Docker Desktop's port forwarder accepts connections before the app
# inside listens, so `curl --retry-connrefused` sees "empty reply" and stops retrying too early.
wait_http() {
  local url=$1 i
  for i in $(seq 1 120); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' "$url")" = 200 ] && return 0; sleep 0.5
  done
  echo "not ready: $url" >&2; return 1
}
