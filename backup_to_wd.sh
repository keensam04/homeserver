#!/bin/bash
if mountpoint -q /mnt/wd_photos; then
    # Dump Immich PostgreSQL database safely
    docker exec immich_postgres pg_dumpall -c -U postgres | gzip > /mnt/wd_photos/homelab_backup/db/immich_db_$(date +%F).sql.gz
    # Keep only the last 7 database dumps
    find /mnt/wd_photos/homelab_backup/db/ -name "immich_db_*.sql.gz" -mtime +7 -delete
fi
