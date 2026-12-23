#!/usr/bin/env bash
# The upgrade a self-hoster does, on Postgres (SPEC-14 §12): build the last
# release's database with that release's own code, put its demo trips in, then
# run this checkout's migrations over it.
#
#   scripts/check_upgrade.sh postgresql+psycopg://user@localhost:5432
#
# Makes and drops a database called `upgrade_check`. Never point it at a server
# that holds real data.
set -euo pipefail
server=$1
export TX_DATABASE_URL="$server/upgrade_check"
last=$(git describe --tags --abbrev=0 --match 'v*')
old=$(mktemp -d)
trap 'git worktree remove --force "$old" 2>/dev/null || true' EXIT

sql() {
  uv run python -c 'import sys, sqlalchemy as sa
e = sa.create_engine(sys.argv[1], isolation_level="AUTOCOMMIT")
with e.connect() as c:
    r = c.execute(sa.text(sys.argv[2]))
    print(r.scalar() if r.returns_rows else "ok")' "$1" "$2"
}
sql "$server/postgres" "DROP DATABASE IF EXISTS upgrade_check"
sql "$server/postgres" "CREATE DATABASE upgrade_check"

echo "== $last, with its demo trips"
git worktree add --quiet --detach "$old" "$last"
(
  cd "$old"
  export TX_DEMO_MODE=true TX_DEMO_USERNAME=demo TX_DEMO_PASSWORD=demo
  uv run --locked alembic upgrade head
  uv run --locked python -c 'from app import demo
from app.db import SessionLocal
with SessionLocal() as s:
    demo.ensure_demo_user(s)'
  uv run --locked python -m app.cli demo-seed
)
before=$(sql "$TX_DATABASE_URL" "SELECT count(*) FROM trip_activities")
[ "$before" -gt 0 ] || { echo "the last release's demo trips weren't written"; exit 1; }

echo "== this checkout's migrations over it"
uv run alembic upgrade head
uv run alembic check
after=$(sql "$TX_DATABASE_URL" "SELECT count(*) FROM trip_activities")
[ "$before" = "$after" ] || { echo "timeline items: $before before, $after after"; exit 1; }
sql "$server/postgres" "DROP DATABASE upgrade_check"
echo "upgraded from $last with $after timeline items"
