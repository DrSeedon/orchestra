# Laptop backup retries

Daily snapshots run independently at 02:00 UTC. The hourly task-store job
also attempts DB replication at :00, even if the push fails. Auxiliary
replication runs at :25. Both use the snapshot lock. Each rsync transfer
gets at most 450 seconds within the 600-second job, with 90 seconds reserved
for checks and shutdown.

- `LAPTOP_DEFERRED progress` reports byte counts for a growing partial whose
  last 64 KiB (or less) match the source at the observed offset. The hourly
  retry resumes it. A full-size partial still needs verification.
- `LAPTOP_DEFERRED budget` or `verification` leaves work for the next run.
  A completed upload requires SHA-256, an archive format check and a
  matching manifest published last. The DB fast path checks manifest text
  and file size. Auxiliary checks also compare the archive digest.
- `BACKUP_FAILURE` requires investigation. Check the step, free space,
  mount, reachability, source stability and last complete DB timestamp.
  No progress, corruption, transport errors or a DB copy older than three
  days still alert. A push failure remains visible even if the DB succeeds.

For an operator retry in the configured backup environment, run
`python scripts/orchestra_backup.py --sync-database-laptop` or
`python scripts/orchestra_backup.py --sync-auxiliary-laptop`.
Neither creates a snapshot or pushes the task store. Check the configured
destination and mount before retrying. The mount guard applies to the DB
under `ORCHESTRA_BACKUP_LAPTOP_MOUNT` and to all auxiliary uploads.

A retained previous upload or missing manifest gets priority at rollover.
Auxiliary families rotate the first transfer slot hourly. Leave partials
in place. Cleanup requires a newer verified pair in the same family, an
exact owned archive or manifest name, and at least seven days without
modification. It skips protected generations, symlinks and shared files.
