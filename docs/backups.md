# Backups

`src/backup.py` writes a compressed, timestamped snapshot of the whole `data/`
directory (all users' tasks, archives, history, preferences and profiles, plus
the indexes and session secret) and deletes snapshots older than 30 days. The
newest snapshot is never deleted. Snapshots are `chmod 600` in a `chmod 700`
directory, because they contain password hashes and the session secret.

## Set up (FreeBSD jail)

Add to the jail's `/etc/crontab` (runs nightly at 3:15am as the service user):

    15 3 * * *  www  /usr/local/bin/python3 /var/www/doit/src/backup.py

Optional settings in `config.json`:

    "backup": {"dir": "/var/backups/doit", "keep_days": 30}

Default location: `/var/www/doit/backups/`. For protection against losing the
whole machine, copy that folder off the server too (e.g. rsync to another box).

## Check

    python3 src/backup.py --list     # snapshots and sizes
    python3 src/backup.py --check    # read the newest one back

## Restore

    service doit stop
    mv /var/www/doit/data /var/www/doit/data.broken
    mkdir /var/www/doit/data
    tar -xzf /var/www/doit/backups/doit-YYYYMMDD-HHMMSS.tar.gz -C /var/www/doit/data
    chown -R www:www /var/www/doit/data
    service doit start

To recover a single user's tasks instead, extract just that file:

    tar -xzf <snapshot> -C /tmp <uuid>/tasks.md

## Per-user export

Settings → Your Data → **Download my data** gives a zip of your own
`tasks.md`, `archive.md`, `history.jsonl` and `preferences.json` (never
`profile.json`, which holds login secrets).
