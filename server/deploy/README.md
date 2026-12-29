# Production Docker deployment

`install.sh` is the only installation/update path. It installs Docker Engine
and Compose from the signed official package repository when necessary;
an existing daemon, its configuration and unrelated containers are preserved.
Supported hosts are Debian/Ubuntu with systemd, Python 3.10+ for local owner
operations, and Docker Compose 2.30+ (`env_file.format: raw`). The runtime
image contains Python/aiohttp only; Qt, FFmpeg, development tools and tests
are not shipped in it.

## Installation and migration

The desktop uploads `app`, `deploy` and `requirements.txt` over its existing
trusted SSH connection, then invokes:

```sh
sudo bash deploy/install.sh --standalone 8443 SERVER_ADDRESS 1024 1024
```

For an existing nginx TLS site:

```sh
sudo bash deploy/install.sh /etc/nginx/sites-available/EXISTING_SITE 8123 DOMAIN
```

The new image is built before stopping the previous service. The installer
keeps the `watchsync` UID/GID, port, certificate fingerprint, analytics,
diagnostics and media directories. A failed cutover restores the preceding
source directory, systemd unit and configuration. The old `.venv` is removed
with that source backup only after readiness succeeds. Nonstandard legacy
data paths are explicitly rejected and rolled back: they require an explicit
data migration, rather than silently starting with an empty directory.

The image tag comes from Docker's actual built image ID, rather than the
source archive hash: refreshing a base image or dependency cannot silently
replace the preceding rollback image. A root-only install journal records
the original paths and identities before cutover. After an interrupted
installation, the next installation recovers it before building another
image. If the writer cannot be confirmed stopped, source, TLS and rollback
copies are retained instead of guessing that cleanup is safe.

`/var/lib/watchsync/{uploads,diagnostics,analytics}` are persistent writable
bind mounts. `/etc/watchsync/server.env` and `compose.env` are root-only
configuration data, never sourced as shell code. TLS files under
`/etc/watchsync/tls` are readable by the service UID and mounted read-only.
The app's existing startup recovery still owns expired uploads and other
temporary media; changing the deployment does not make transient rooms
persistent.

`watchsync.service` owns restarts; Compose does not also restart the app.
SIGTERM reaches Python through Docker's init process. Stop allows up to ten
minutes for physical cleanup before the explicit kill boundary; systemd has
an additional minute. Readiness requires a successful local `/healthz` with
the current protocol version and `status=ok`, after application startup.

## Security boundary

The server runs with its unprivileged host UID, a read-only image, all Linux
capabilities dropped, `no-new-privileges`, a bounded non-executable `/tmp`
and a private PID/IPC namespace. No Docker socket, host home, SSH directory,
host runtime socket, host `/proc` or `/sys` is mounted. Resource defaults
match the old unit: 128 MiB RAM, 0.4 CPU and 64 tasks. Explicit pre-existing
memory/CPU/task overrides are retained.

The deployment deliberately uses **host networking**. This preserves the
existing localhost nginx integration and host firewall semantics; Docker
published ports can bypass UFW. It means a compromised container can reach
VPS localhost services and initiate outgoing connections. It is **not network
isolation**, does not isolate the host nginx, and does not make an untrusted
server safe for a client. Client-side authorization, URL/path validation and
media isolation remain required independently of Docker.

The official contracts are [Compose service settings](https://docs.docker.com/reference/compose-file/services/),
[Docker firewall limitations](https://docs.docker.com/engine/install/debian/#firewall-limitations)
and [bounded local logging](https://docs.docker.com/engine/logging/configure/).

## Owner operations

```sh
sudo bash /opt/watchsync/deploy/configure.sh 2048 1024
sudo /opt/watchsync/deploy/docker.sh health
sudo /opt/watchsync/deploy/docker.sh logs
sudo /opt/watchsync/deploy/docker.sh analytics --days 30
sudo /opt/watchsync/deploy/docker.sh backup /var/backups/watchsync.tar.gz
sudo /opt/watchsync/deploy/docker.sh restore /var/backups/watchsync.tar.gz
sudo /opt/watchsync/deploy/docker.sh tariff /root/watchsync-tariff.json
```

Configure changes the root-only env file, recreates the container, waits for
readiness and rolls back on failure; it neither uploads source nor rebuilds.
The desktop log export automatically reads Docker logs for Docker installs
and journald for an older server. Docker's `local` log driver rotates three
files of at most 5 MiB; diagnostics and analytics retain their existing
application-owned budgets. Old app image tags are removed without force,
retaining the current and preceding image. Shared Docker caches are not pruned.

The read-only owner snapshot identifies the labelled Python container rather
than measuring `docker wait`. It reads durable analytics through the existing
SSH owner, never a public administration route. Histories and tariff data
remain in the persistent SQLite database.

A backup briefly stops a running service so SQLite/WAL and media are
consistent. The archive includes configuration and the private TLS key:
it is created with mode 0600 and must stay private. Destination must be
outside service directories and must not already exist. Restore validates
archive paths/types before changing live files, stages files on their target
filesystems, preserves the locally installed image/account/resource limits,
and rolls back if readiness fails. A root-only recovery record lets the next
supervisor startup finish or roll back an interrupted restore; PID/start
identity prevents recovery from racing an active restore.

Backup also records its exact temporary archive and prior active state before
stopping the service. Recovery removes only that recorded file with the same
filesystem identity and resumes the preceding active service. Install,
backup and restore recovery share the deployment lock. Supervisor recovery
does not issue a synchronous start/stop job for its own systemd unit; the
current activation continues after file recovery. Administrative recovery
can also be invoked directly with
`sudo python3 /opt/watchsync/deploy/runtime.py recover`.

The tariff JSON has exactly `currency` (three uppercase letters),
`period_days` (integer 1–366), `direction` (`ingress`, `egress` or `both`),
`included_bytes` (nonnegative integer), `fixed_cost` and `cost_per_gib`
(finite nonnegative amounts). It changes only the existing analytics tariff;
the estimate is not a provider invoice. SQLite writes use the service UID.

Uninstall keeps its existing explicit destructive meaning: stop the actual
writer, remove only the owned container/images, service source, data, TLS,
account and nginx include. Make a backup first if data must be retained.
The shared Docker engine, repository, cache and unrelated workloads remain.
