#!/bin/bash
# Runs once, on first initdb of the primary's data directory only (the
# official postgres image skips docker-entrypoint-initdb.d on a volume
# that already has a database in it). Creates the role the replica uses
# to stream, and opens pg_hba.conf for replication connections from
# anywhere on the compose network.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<-SQL
    CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '${REPLICATION_PASSWORD}';
SQL

echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"
