#!/bin/sh
# Entrypoint for db-replica. On an empty data dir, waits for the primary
# to accept connections, then takes a base backup over the replication
# protocol and writes standby.signal + primary_conninfo (via -R) so the
# server starts in standby mode and streams from the primary. On a data
# dir that already has a backup (container restart), skips straight to
# starting postgres, which is then a standby already and just resumes
# streaming.
set -eu

: "${PGDATA:=/var/lib/postgresql/data}"
: "${PRIMARY_HOST:=db}"
: "${PRIMARY_PORT:=5432}"
: "${REPLICATION_USER:=replicator}"
: "${REPLICATION_PASSWORD:?REPLICATION_PASSWORD must be set}"
# A standby must start with max_connections at least as high as the
# primary's, or recovery refuses to start. Keep this equal to the
# primary's own -c max_connections setting.
: "${PRIMARY_MAX_CONNECTIONS:=200}"

if [ -z "$(ls -A "$PGDATA" 2>/dev/null)" ]; then
    echo "db-replica: data dir empty, waiting for primary at $PRIMARY_HOST:$PRIMARY_PORT"
    until PGPASSWORD="$REPLICATION_PASSWORD" pg_isready -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U "$REPLICATION_USER" -d postgres >/dev/null 2>&1; do
        sleep 1
    done

    mkdir -p "$PGDATA"
    chown -R postgres:postgres "$PGDATA"
    chmod 700 "$PGDATA"

    echo "db-replica: taking base backup from primary"
    su-exec postgres pg_basebackup \
        -D "$PGDATA" -Fp -Xs -P -R \
        -d "host=$PRIMARY_HOST port=$PRIMARY_PORT user=$REPLICATION_USER password=$REPLICATION_PASSWORD application_name=db-replica"
    echo "db-replica: base backup complete"
fi

exec docker-entrypoint.sh postgres -c "max_connections=$PRIMARY_MAX_CONNECTIONS"
