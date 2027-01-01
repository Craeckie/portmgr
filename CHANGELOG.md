# Changelog

What changed in each release of portmgr. The section of a version is also the body of its GitHub release, so a version bump in `pyproject.toml` always comes with its section here.

## [Unreleased]

## [1.22.0] - 2027-01-01

### Added
- `PORTMGR_PUSH_REGISTRY=<registry>=<push address>` lets `r` push the images of a registry to another address, such as a second port that asks for a login. Compose files and pulls keep the registry's normal name.

### Changed
- `r` lists a stack under "Failed containers" when a push fails, and records it as `failed` in `PORTMGR_RESULTS`. Before, a failed push was only printed.

## [1.21.0] - 2026-12-25

### Added
- `PORTMGR_JOBS=4` runs `p`, `u`, `s`, `c` and `t` on up to 4 stacks at once and prints each stack's output in one piece when it is done. Stacks that fail in `u` are tried once more at the end, one at a time, in case they needed a network or volume of a stack that was still starting. Unset or `1`, stacks run one after the other as before.

### Changed
- `p`, `u`, `s`, `c` and `t` list a stack under "Failed containers" when docker compose fails, and record it as `failed` in `PORTMGR_RESULTS`. Before, they always counted as successful.

### Fixed
- Relative paths in `PORTMGR_LOG_DIR`, `PORTMGR_RESULTS` and `PORTMGR_STOP_FILE` start at the directory portmgr was started in, not at each stack's directory.

## [1.20.1] - 2026-12-24

### Fixed
- `D` no longer unseals `*.age` files inside a stack's bind-mounted data: in a git checkout it only takes the files git tracks, submodules included. Before, it could write another checkout's secrets as plaintext into that data, or stop at a passphrase prompt for them.

### Changed
- `D` in a git checkout leaves untracked `.age` files sealed and names those beside a compose file; `git add` them first, or use `portseal d <file>`.
- Outside a git checkout, `D` no longer enters nested repositories, and never prompts for a passphrase-sealed file below a stack's directory.

## [1.20.0] - 2026-12-19

### Added
- `PORTMGR_IDENTITY_PASSPHRASE`: the passphrase of a passphrase-protected identity file (`age -p`, e.g. the recovery key) for runs with no terminal, such as Ansible's `command` module. Without it, `portseal d`/`k` asks only on `/dev/tty` and fails with "no terminal to ask on".

## [1.19.1] - 2026-12-12

### Fixed
- `U --status` shows the MariaDB/MySQL server version again: a missing `mysql_upgrade_info` made every such service print `running (version unknown)`.
- `U --status` labels MySQL images (`mysql/mysql-server`, `mysql`) as `mysql` instead of `mariadb`.

## [1.19.0] - 2026-12-12

### Added
- `portmgr U` upgrades a stack's PostgreSQL to the major of its compose image by dump and restore: it checks space, extensions, md5 hashes and clients first, dumps with the new image's tools into `.dbup/`, restores into `<mount>/<major>/docker` and compares row counts table by table. On any difference it deletes the new cluster and starts the old one again; the old cluster is never written to.
- `portmgr U --status` reports every database service of a tree read-only (versions, size, layout, missing extensions, clients from other stacks), `--stop-clients` also stops and restarts other stacks' clients, and `--prune` deletes the dumps and old clusters afterwards.

### Changed
- `u` skips a stack whose PostgreSQL data still needs `portmgr U`, or whose `PGDATA` is on no mount, instead of starting an empty database; the old containers keep running. `PORTMGR_DB_GUARD=off` turns the check off.

## [1.18.0] - 2026-12-10

### Added
- `portmgr D` also unseals below every listed directory that has neither a compose file nor a sub file, such as `_includes/`: list it in a dckrsub file and one `portmgr D` on a host unseals everything that host's stacks need. Compose commands ignore such directories. A file reached twice is unsealed once.

## [1.17.3] - 2026-12-10

### Fixed
- `portseal d` silently left out every file whose plaintext already existed, so a run looked like it had unsealed only some files. It now lists each one as `exists, kept` and counts them in the summary (`--force` overwrites).

## [1.17.2] - 2026-12-10

### Fixed
- `portseal d`/`k` with a passphrase-protected identity (`PORTMGR_IDENTITY=key.age`) failed on every file with `Passphrase for …: no terminal to ask on`, even in a terminal: the prompt was written to `/dev/tty` opened read-only. The interactive `PORTMGR_PASSPHRASE` prompt for old scrypt files had the same bug.
- An identity that can't be loaded (wrong passphrase, missing file, no terminal) now stops `d`/`k` after one error instead of failing, or asking again, once per file.

## [1.17.1] - 2026-11-30

### Fixed
- `r` and `b` failed with `service "…" declares unknown service "…" as additional contexts` when a build used `additional_contexts: x: service:<name>` and `<name>` was a build-only base behind a profile. The build file now carries every service named that way (transitively, whatever its profile); `r` still builds and pushes only the service itself, compose builds the base as its dependency.

## [1.17.0] - 2026-11-23

### Added
- `r`'s build timeout is configurable: `PORTMGR_BUILD_TIMEOUT` sets the default (still 20 minutes when unset), and a service's `x-portmgr-build-timeout` overrides it. Both take seconds or a duration such as `60m` or `1h30m`.

### Fixed
- `r` reported a stack as successful when a service failed to build or timed out but a later service in the same stack built fine.
- `r` with `PORTMGR_MULTI_PLATFORM` reported a timed-out build as successful.
- A timed-out build now says how long it ran: `Build timed out after 1h00m.`

## [1.16.1] - 2026-11-16

### Fixed
- `r` and `b` failed with `service "…" refers to undefined build secret …: invalid compose project` for a service with `build.secrets`: the build file now carries the top-level `secrets:` entries the builds use (and only those).

## [1.16.0] - 2026-11-12

### Added
- `r --no-cache` rebuilds every layer (`compose build --no-cache`, `buildx bake --no-cache`). `--pull` alone refreshes `FROM` but keeps a cached `RUN apt-get install` layer, so distro-package security fixes in a locally built image can lag until the base image changes.

### Fixed
- `r` no longer triggers Docker Compose's deprecation warning for `--ignore-push-failures`; it pushes with `--ignore-missing`. A failed push now shows as `Error pushing <service>!` instead of passing silently.

## [1.15.0] - 2026-11-02

### Added
- `PORTMGR_LOG_DIR` writes each stack's output to its own log file and leaves one status line per stack on stdout: `-> <stack> OK|FAILED|SKIPPED (3m12s)`.
- `PORTMGR_RESULTS` appends one JSON line per stack: stack, command, exit code, status, start, duration, log file and, for `r` and `b`, the images the stack builds.
- `PORTMGR_STOP_FILE` skips the remaining stacks once the file exists, so a watcher can stop a run whose failures all have the same cause.

### Fixed
- In a cron job or any other pipe, `-> <stack>` and portmgr's error lines now come before that stack's docker output instead of all together at the end of the log.
- `b` passes the shell's environment to `docker compose build` again (it used to pass only the two BuildKit variables, dropping `PATH`, `HOME` and `DOCKER_CONFIG`).

## [1.14.0] - 2026-11-02

### Fixed
- `r` and `b` work on a host that can't unseal a stack's `.env` or its `extends` files: they no longer stop at `docker compose config`, which needs both just to list the services.
- `portmgr E pass` seals the file `pass`. Before, a file name made only of command letters (`pass`, `dup`) was run as commands: `E pass` pulled, opened the attach picker and stopped the stack.

### Changed
- The command line follows tar/getopt rules: `pul`, `-pul`, `-p -u -l` and `pu -l` all work, a word of command letters counts only in first position, and everything after the commands is an argument.
- A stray word is an error (exit 2) and runs nothing: `portmgr l db` no longer runs logs, down and build, and `portmgr u wiki` no longer starts every stack.
- `D --force` is the only spelling; `--force D` is an error.
- `r` and `b` read each service's `build`, `image` and `platform` from the compose file itself and build from `.portmgr-build.yml`, a temporary file next to it holding only those; variables in them still come from `.env` and the shell.
- A service whose `build:` comes only through `extends` is no longer built by `r` and `b`; give it its own `build:`.
- If the compose file can't be read as YAML, `r` and `b` fall back to `docker compose config` with a one-line note.

## [1.13.0] - 2026-10-22

### Added
- Per-host sealing: with a `seal-recipients.yml`, each file is sealed only to the SSH keys of the hosts that run it, plus a recovery key, so a host can unseal its own secrets and nothing else. The hosts come from path rules or from each host's `dckrsub-<host>.yml` chain. See [docs/sealing.md](https://github.com/Craeckie/portmgr/blob/master/docs/sealing.md).
- `portseal` command: `portseal e` seals files, `portseal d` unseals every `*.age` below a path, `portseal k` reseals files whose recipients changed (also from the passphrase, without writing plaintext), and `portseal s` shows who can unseal each file. It works outside compose trees too.
- `PORTMGR_IDENTITY` names the private keys to unseal with (default `~/.ssh/id_ed25519`); a passphrase-protected age key file asks for its passphrase.

### Changed
- `D` also unseals files in subdirectories of a stack, such as `config/settings.yml.age`, and skips files that weren't sealed for this host instead of failing.
- Files without a `seal-recipients.yml` are still sealed with `PORTMGR_PASSPHRASE`, and passphrase-sealed files keep unsealing as before.

## [1.12.0] - 2026-10-20

### Changed
- `dckrsub.yml` is always followed, also when `PORTMGR_SUB_NAME` names other files. `PORTMGR_SUB_NAME=dckrsub-web.yml` now means `dckrsub-web.yml` plus `dckrsub.yml` in every directory, so the files a host reads no longer depend on whether you remembered to list `dckrsub.yml`.

## [1.11.1] - 2026-09-25

### Fixed
- `R` works with MySQL images that only ship the `mysql` client, such as `mysql/mysql-server`, instead of failing with an empty error message.
- `R` changes the password of every host entry of an account (`root@localhost` and `root@%` alike), so no entry is left on the old password.
- `R` writes the new password to the variable the compose file reads: `MYSQL_ROOT_PASSWORD: "${MYSQL_ROOT_PASS}"` updates `MYSQL_ROOT_PASS` in `.env`, not `MYSQL_ROOT_PASSWORD`. Values that mix a reference with other text are not rotated.
- `R` on postgres works when no database is named after the user.
- Failed commands inside the container report their exit code and output.

### Changed
- `R` prints the old and new value of every rotated password on separate lines, also when a service was only partly rotated, so you can update other places that use it. The output contains the passwords in clear text.

## [1.11.0] - 2026-09-25

### Added
- `M` moves literal `environment:` values from the compose file into `.env` and replaces them with `"${NAME}"`, so only `.env` needs sealing. It asks which values to move, with secret-looking keys preselected, shows a preview and leaves the rest of the compose file untouched, comments included.

## [1.10.1] - 2026-09-25

### Changed
- A `.migrated` marker always makes `S` report a service as `DONE`, even if the compose file still contains something that looks like a secret. The `INCONSISTENT` state is gone.
- `E` no longer adds the sealed file to `.gitignore`; make sure `.env` is ignored yourself.

## [1.10.0] - 2026-06-15

### Added
- `R` rotates postgres and mariadb passwords: it sets a new random password in the running container and writes it to `.env`.

### Changed
- The secret commands are uppercase: `e` → `E` (seal), `x` → `D` (unseal), `m` → `S` (status).

## Earlier versions

See the [GitHub releases](https://github.com/Craeckie/portmgr/releases).
