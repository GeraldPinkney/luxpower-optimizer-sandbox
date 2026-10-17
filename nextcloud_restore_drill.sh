#!/bin/bash
# Restore drill v2: start a throwaway mysqld on a copy of the mirrored datadir and
# run a SQL-level integrity check across every Nextcloud table (mysqlcheck is not
# installed on this host, so use CHECK TABLE via the server itself).
set -u
SRC=/mnt/backup/var/lib/mysql
DRILL=/var/tmp/restoretest
SOCK=/var/tmp/restoretest.sock
ERR=/var/tmp/restoretest.err

rm -rf "$DRILL"
cp -a "$SRC" "$DRILL"
chown -R mysql:mysql "$DRILL"

nohup mysqld --user=mysql --datadir="$DRILL" --socket="$SOCK" \
  --pid-file=/var/tmp/restoretest.pid --skip-networking --skip-grant-tables \
  --innodb-buffer-pool-size=64M --log-error="$ERR" >/dev/null 2>&1 &

UP=0
for _ in $(seq 1 30); do
  mysqladmin --socket="$SOCK" ping >/dev/null 2>&1 && { UP=1; break; }
  sleep 1
done
[ "$UP" -eq 1 ] || { echo "DRILL RESULT: mysqld failed to start"; tail -20 "$ERR"; exit 1; }
echo "mysqld running on the mirrored datadir"

mysql --socket="$SOCK" -N -B -e "
SELECT CONCAT('nextclouddb tables: ', COUNT(*)) FROM information_schema.tables WHERE table_schema='nextclouddb';
SELECT CONCAT('oc_filecache rows: ', COUNT(*)) FROM nextclouddb.oc_filecache;
SELECT CONCAT('oc_accounts rows: ', COUNT(*)) FROM nextclouddb.oc_accounts;
SELECT CONCAT('longest user uid: ', MAX(uid)) FROM nextclouddb.oc_accounts;
"
echo "row lengths from real data: $(mysql --socket="$SOCK" -N -B -e "SELECT SUM(LENGTH(path)) FROM nextclouddb.oc_filecache;")"

echo "=== CHECK TABLE across nextclouddb (all 135 tables) ==="
mysql --socket="$SOCK" -N -B -e "
SELECT GROUP_CONCAT(CONCAT('CHECK TABLE \`', table_name, '\`;') SEPARATOR ' ')
FROM information_schema.tables WHERE table_schema='nextclouddb' AND table_type='BASE TABLE';" \
| mysql --socket="$SOCK" nextclouddb 2>&1 | awk '{print $NF}' | sort | uniq -c | sort -rn

echo "=== shutdown + cleanup ==="
mysqladmin --socket="$SOCK" shutdown 2>/dev/null
sleep 3
pgrep -f "datadir=$DRILL" >/dev/null 2>&1 && { pkill -f "datadir=$DRILL"; sleep 2; }
rm -rf "$DRILL"
echo "DRILL COMPLETE"
