#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

for executable in npm uv pg_config; do
    if ! command -v "$executable" >/dev/null; then
        printf 'Install %s and add it to PATH.\n' "$executable" >&2
        exit 1
    fi
done
pg_bin="$(pg_config --bindir)"
for executable in initdb pg_ctl createdb; do
    if [[ ! -x "$pg_bin/$executable" ]]; then
        printf 'PostgreSQL tool %s is missing from %s.\n' "$executable" "$pg_bin" >&2
        exit 1
    fi
done

web_port="${PGSNOOP_DEMO_PORT:-8765}"
if [[ ! "$web_port" =~ ^[0-9]{1,5}$ ]] || (( 10#$web_port < 1 || 10#$web_port > 65535 )); then
    printf 'PGSNOOP_DEMO_PORT must be a port number from 1 to 65535.\n' >&2
    exit 1
fi

if [[ "${PGSNOOP_DEMO_ROWS+x}" == x && ! "$PGSNOOP_DEMO_ROWS" =~ ^[0-9]+$ ]]; then
    printf 'PGSNOOP_DEMO_ROWS must be a nonnegative integer.\n' >&2
    exit 1
fi

npm --prefix demo/frontend ci --no-fund --no-audit
npm --prefix demo/frontend run build

cluster="$(mktemp -d /tmp/pgsnoop-demo.XXXXXX)"
web_pid=""
cleanup() {
    if [[ -n "$web_pid" ]]; then
        kill "$web_pid" 2>/dev/null || true
        wait "$web_pid" 2>/dev/null || true
    fi
    if [[ -f "$cluster/data/postmaster.pid" ]]; then
        if ! "$pg_bin/pg_ctl" -D "$cluster/data" -m fast -w stop >/dev/null; then
            printf 'PostgreSQL data and logs remain at %s.\n' "$cluster" >&2
            return
        fi
    fi
    rm -rf -- "$cluster"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

export PGSNOOP_DEMO_SOCKET="$cluster/socket"
mkdir "$PGSNOOP_DEMO_SOCKET"
"$pg_bin/initdb" -D "$cluster/data" -U pgsnoop_demo --auth=trust --encoding=UTF8 --locale=C >/dev/null
"$pg_bin/pg_ctl" -D "$cluster/data" -l "$cluster/postgres.log" -o "-h '' -k $PGSNOOP_DEMO_SOCKET -p 5432" -w start >/dev/null
"$pg_bin/createdb" -h "$PGSNOOP_DEMO_SOCKET" -p 5432 -U pgsnoop_demo pgsnoop_playground

django=(uv run --no-project --python "${PGSNOOP_DEMO_PYTHON:-3.13}" --with "${repo_root}[test]" python -m django)
"${django[@]}" migrate --settings=demo.settings --noinput
"${django[@]}" seed_demo --settings=demo.settings
"${django[@]}" check --settings=demo.settings --deploy --tag database --database default

printf '\nSearch playground at http://127.0.0.1:%s/\n\n' "$web_port"
"${django[@]}" runserver "127.0.0.1:$web_port" --settings=demo.settings --noreload --insecure &
web_pid=$!
wait "$web_pid"
