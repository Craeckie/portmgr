# portmgr
portmgr is a wrapper around [docker-compose](https://docs.docker.com/compose/) that allows running typical docker-compose commands recursively. Additionally, it shortens commands to a single letter.

Let's say you have organized your compose files like this, you just add a `dckrsub.yml` in each parent folder:
<pre>
docker/
├── <b>dckrsub.yml</b>
├── reverse-proxy/
│   └── docker-compose.yml
├── storage
│   ├── <b>dckrsub.yml</b>
│   ├── nextcloud/
│   │   └── docker-compose.yml
│   └── immich/
│       └── docker-compose.yml
└── scripts
</pre>

Each `dckrsub.yml` has a list of subdirectories, which portmgr should decend into.
For example, the `dckrsub.yml` in `docker/` might look like this:
```yaml
- reverse-proxy
- storage
```

And the `dckrsub.yml` in `docker/storage/` like this:
```yaml
- nextcloud
- immich
```

Now, if you run `portmgr u` in `docker/` it will run `docker compose up -d` in `reverse-proxy/`, `storage/nextcloud/` and `storage/immich/`.

portmgr starts from the current directory, so when running it in `docker/storage/`, it will run `docker compose` only in `nextcloud/` and `immich/`. You can also use it in a directory with a `docker-compose.yml` as a shortener for docker-compose commands.

### One tree for several hosts
To deploy a different set of stacks on each host from the same tree, set `PORTMGR_SUB_NAME` to a host-specific file name, e.g. `PORTMGR_SUB_NAME=dckrsub-web.yml`. In every directory portmgr then follows `dckrsub-web.yml` **and** `dckrsub.yml`, if they exist, and runs each stack once. So `dckrsub.yml` lists what every host runs, and `dckrsub-<host>.yml` adds what only that host runs. Several names can be given, separated by spaces, commas or semicolons; `dckrsub.yml` is always followed last.

### Commands
The following commands are available. The respective docker-compose commands are in brackets.

```
  u   Create and start containers (up)
  p   Pull images (pull)
  s   Stop services (stop)
  d   Stop and remove containers (down)
  l   Show container logs (logs)
  a   Run shell in container (exec -it <service> sh)
  b   Build images (build)
  c   List containers (ps)
  t   List processes in containers (top)
  r   Build and push to registry (build, push)
  v   Scan container images for vulnerabilities
  E   Encrypt/seal secret file(s) with age (requires portmgr[secrets])
  D   Decrypt/unseal sealed secret files (requires portmgr[secrets])
  S   Show secret migration status (requires portmgr[secrets])
  M   Move literal environment values from the compose file into .env
  R   Rotate postgres/mariadb passwords and write new values to .env
  U   Upgrade PostgreSQL to the major of its image by dump/restore
```

You combine multiple commands. For example `portmgr dul`, runs docker compose with `down`, `up` and `logs`, thus stopping, removing and starting all containers and then showing the logs.

Commands are read the way `tar` reads its options: `dul`, `-dul`, `-d -u -l` and `du -l` are the same, but a word of command letters only counts in first position. Everything after the commands is an argument, never a command, so `portmgr E pass` seals the file `pass`. Only `E` (files), `D` (`--force`) and `U` (`--status`, `--stop-clients`, `--prune`, `--yes`) take arguments; a stray word such as `portmgr du l` is an error and runs nothing.

### Building images
`b` and `r` read the `build`, `image` and `platform` of every service that has its own `build:` straight from the compose file and run `docker compose -f .portmgr-build.yml build` (`r` also `push`, or `docker buildx bake` with `PORTMGR_MULTI_PLATFORM`) on a temporary file holding only those keys, removed afterwards. A host that only builds images doesn't need the stack's `.env`, sealed `extends` files or anything else the rest of the compose file refers to. Services with `profiles:` are built only when `COMPOSE_PROFILES` names one of them.

`r` stops a build after 20 minutes. `PORTMGR_BUILD_TIMEOUT` changes that default, and a service can set its own with the compose extension key `x-portmgr-build-timeout` (Compose itself ignores `x-` keys, and portmgr leaves it out of the build file). Both take seconds or a duration such as `90s`, `60m` or `1h30m`; an invalid value is reported and ignored. A timed-out build prints `Error building <service>! Build timed out after 1h00m.` and fails the stack.

```yaml
services:
  main:
    image: registry.example/app
    build: https://github.com/example/app.git#v1.2.3
    x-portmgr-build-timeout: 60m
```

#### Pushing to another address
Some registries take pulls and pushes at different addresses, e.g. a gateway that serves everyone read-only and asks for a login on a second port. With `PORTMGR_PUSH_REGISTRY=<registry>=<push address>`, e.g. `registry.example=registry.example:8443`, the compose files keep `image: registry.example/app` and `r` pushes that image (and its `build.tags`) as `registry.example:8443/app`: it builds as before, adds that tag, pushes it and removes the tag again. With `PORTMGR_MULTI_PLATFORM`, bake gets the push names as the tags. Images of other registries are pushed as usual. Log in once with `docker login <push address>`.

### Several stacks at once
With `PORTMGR_JOBS=4` in the environment, `p`, `u`, `s`, `c` and `t` run on up to 4 stacks at the same time. Unset or `1`, stacks run one after the other. All other commands always do, so the variable can stay set permanently.

- Stacks start in the usual order (`s`: reversed), but finish in any order. Each one's output, stdout and stderr together, is printed in one piece when it is done; on a terminal a last line shows which stacks are running.
- `portmgr pu` finishes all pulls before the first `up`.
- Stacks that fail in `u` are tried once more at the end, one at a time and in order, because a network or volume from another stack may not have existed yet. A stack that `u` skips because of its database (see [Database major upgrades](#database-major-upgrades)) is not tried again.
- Ctrl-C stops all running stacks and starts no more; a second one kills them.

### Unattended runs (cron)
portmgr's stdout is line-buffered and flushed before every subprocess, so each `-> <stack>` line comes before that stack's output also when stdout is a pipe or a file. Three environment variables help a script that runs portmgr unattended; without them nothing changes:

| Variable | Effect |
|---|---|
| `PORTMGR_LOG_DIR=<dir>` | Each stack's output, portmgr's own and every subprocess's, goes to `<dir>/<stack>.log` (`/` in the stack's path becomes `__`). stdout keeps one line per stack: `-> <stack> OK\|FAILED\|SKIPPED (3m12s)`. A second command in the same run (`portmgr br`) appends to the same log. |
| `PORTMGR_RESULTS=<file>` | Appends one JSON line per stack and command: `stack`, `command`, `rc` (null when skipped), `status` (`ok`, `failed`, `skipped`), `start` (UTC, ISO 8601), `duration_s`, `log` (path or null), `images` (for `r` and `b`: the `image:` of each service with its own `build:`, variables expanded from the shell and `.env`; otherwise `[]`). With `PORTMGR_JOBS` the lines are in the order the stacks finish; a stack `u` tried twice gets one line, for the second try. |
| `PORTMGR_STOP_FILE=<file>` | Once this file exists, every stack not started yet is skipped and recorded as `skipped`; the stacks that are running finish. Lets a watcher stop a run whose failures all share one cause. |

### Database major upgrades
A new PostgreSQL major doesn't read the old major's data dir, and since 18 the official image keeps its data in `/var/lib/postgresql/<major>/docker` instead of `/var/lib/postgresql/data`. `portmgr U` moves a stack's data to the major of its compose image by dump and restore, and never writes to the old cluster.

To upgrade, mount the data dir **one level up** and bump the image in one change, then run `U` in the stack:

```yaml
services:
  db:
    image: postgres:18          # was postgres:14
    volumes:
      - ./db:/var/lib/postgresql  # was ./db:/var/lib/postgresql/data
```

```
git pull && portmgr U
```

The new cluster goes to `./db/18/docker`, next to the old one, which stays where it was: reverting the compose change goes back to it. A later 18 → 19 needs only the tag.

`U`, for each PostgreSQL service with no cluster at its image's `PGDATA` but an older one below the same mount:
1. Checks, without changing anything: the old container runs and its data is that older cluster; there is twice the database size free (and the size again for the dump); the new image has every extension in use; no role has an md5 password hash unless `POSTGRES_HOST_AUTH_METHOD=md5`; no `pg_dump` is running; the new image's client can log in to the old server.
2. Stops the other services of the stack. Connections from other stacks' containers stop it, unless `--stop-clients` is given: then they are stopped too and started again at the end.
3. Dumps roles and every database into `.dbup/<date>-<service>-<old>to<new>/` with the **new** image's `pg_dumpall`/`pg_dump`, run in the old container's network namespace, then stops (doesn't remove) the old container.
4. Starts the new image without network on `<mount>/<major>`, with the service's environment, user and command, and restores with `pg_restore`. Each database keeps its owner, encoding and collation.
5. Compares databases, encodings and collations, extensions, roles and the exact row count of every table. On any difference, and on any error or Ctrl-C up to here, it deletes the new cluster and starts the old container and the stack again.
6. Runs `docker compose up -d`. Settings the old cluster had set in `postgresql.conf` or on its command line, and the new one doesn't, are listed so they can go into `command: -c …`.

`portmgr U --status` is a read-only report for every database service: image and running version, size, free space, layout state, extensions missing in the new image, clients from other stacks, md5 hashes, and for MariaDB the server version and whether the tag floats. It is safe to run over a whole tree.

`portmgr U --prune` deletes `.dbup/` and the old clusters, once the new server runs. It asks first, unless `--yes` is given.

Only bind mounts are supported, and only PostgreSQL. A MariaDB service is reported but not upgraded.

**`u` doesn't start such a stack.** Without the guard, a tag-only bump would start an empty database: the 18 image doesn't notice an old cluster at `14/data`. So `u` skips a stack with a PostgreSQL service that still needs `U`, or whose `PGDATA` is on no mount while something is mounted below `/var/lib/postgresql`. It prints why and leaves the old containers running; the rest of the tree goes on. The check reads the data dir directly, or in a throwaway container of the service's image when the dir isn't readable. `PORTMGR_DB_GUARD=off` turns it off.

### Installation
```
sudo pip install portmgr
```

Or build it from source (here using the latest commit on master branch)
```
sudo pip install https://github.com/Craeckie/portmgr.git
```

### Sealing secrets

portmgr can encrypt secret-bearing files (`.env`, config files) with [age](https://age-encryption.org/) so they are safe to commit to git. Decryption happens once at setup time; the plaintext files remain on disk for Docker to use normally. With a `seal-recipients.yml`, each file is sealed only to the hosts that run it (their SSH keys) plus a recovery key; without one, all files share one passphrase. [docs/sealing.md](https://github.com/Craeckie/portmgr/blob/master/docs/sealing.md) covers the recipients file, host and recovery keys, adding hosts and moving from a passphrase.

**Requires the `secrets` extra:**
```
pip install portmgr[secrets]
```

**Move secrets out of the compose file first** (run inside a service directory, or above it to go through every stack):
```
portmgr M
```
Lists each literal `environment:` value with secret-looking keys (password, token, key, …) preselected, asks which to move, previews the result and asks for confirmation. Each chosen value is appended to `.env` (created with mode 600 if missing) and replaced in the compose file with `"${NAME}"`; nothing else in the compose file changes, comments included. `NAME` is the key itself, or `<SERVICE>_<KEY>` when that name is already used with another value, is referenced elsewhere in the file, or is set in your shell (which would override `.env`). Values that already reference a variable, span several lines, use YAML anchors or tags, or that compose would re-type (`True`, `0o17`, `1.50`, …; quote them to move them) are left alone with a note. Then seal `.env` as below and commit the compose file.

**Seal a file** (run inside a service directory):
```
portmgr E .env
```
This creates `.env.age` and writes a `.migrated` marker. Commit the `.age` file and `.migrated`; never commit the plaintext — `E` does not touch `.gitignore`, so make sure `.env` is ignored yourself.

**Decrypt on a new server** (run from any ancestor directory):
```
portmgr D
```
Recurses via `dckrsub.yml` and decrypts every `*.age` whose plaintext is missing, in each stack's directory and below it and in each listed directory without a compose file (list `_includes` in a dckrsub file to have it unsealed). In a git checkout only files that git tracks (submodules included) are decrypted, so sealed files inside a stack's bind-mounted data are left alone; a new `.age` file needs a `git add` first, or `portseal d <file>`. Files not sealed for this host are skipped. Use `portmgr D --force` to overwrite existing plaintext from the sealed copy.

**Outside a compose tree, or for the whole tree at once**, use `portseal` (installed with portmgr):
```
portseal e <file>…        # seal
portseal d [path…]        # unseal every *.age below the paths
portseal k [path…]        # reseal files whose recipients changed
portseal s [path…]        # show who can unseal each file
```

**Check migration progress:**
```
portmgr S
```
Reports `DONE`, `PENDING`, or `CLEAN` for each service and prints a summary tally. A `.migrated` marker always means `DONE`, even if the compose file still contains what looks like a secret — create it by hand for services that need no sealing. `CLEAN` only means nothing was *detected*; `portmgr u`'s footer still counts a `CLEAN` service as unsealed until it has a `.migrated`.

**Rotate database passwords:**
```
portmgr R
```
Finds postgres and mariadb/mysql services in each compose stack, generates a new random password, runs `ALTER USER` in the running container, and writes the new value(s) to `.env`. For mariadb/mysql it uses the `mariadb` client, or `mysql` where that is the only one (e.g. `mysql/mysql-server`), and changes the password of every host entry of the account (`root@localhost` and `root@%` alike). The value goes into `.env` under the variable the compose file reads: `MYSQL_ROOT_PASSWORD: "${MYSQL_ROOT_PASS}"` updates `MYSQL_ROOT_PASS`. A value that mixes a reference with other text (`pre${X}`) is not rotated. If a password was previously hardcoded in the compose file rather than referenced via `${VAR}`, a warning is printed reminding you to update the compose file to use the variable reference.

Every rotated password is printed under its `.env` name, with the old and the new value each on its own `old:` / `new:` line, also when only part of a service could be rotated, so you can replace the old value wherever else it is configured. The output contains the passwords in clear text; keep it out of logs you share. Re-seal `.env` with `portmgr E .env` afterwards if you keep a `.env.age`.

**Keys:** files sealed to host keys are unsealed with `~/.ssh/id_ed25519`, or the keys in `PORTMGR_IDENTITY` (comma-separated paths). For passphrase-sealed files portmgr prompts once and caches the passphrase for the rest of the run; for non-interactive use, set `PORTMGR_PASSPHRASE=<passphrase>`. A passphrase-protected identity file (`PORTMGR_IDENTITY=recovery.txt.age`) asks on the terminal; for non-interactive use set `PORTMGR_IDENTITY_PASSPHRASE=<passphrase>`.

After running `portmgr u`, a footer line is printed if any services have not yet been sealed.

### Tipps
If you use portmgr a lot like me, you might want to shorten it to one letter. For bash, you can add `alias p='portmgr'` to `~/.bashrc`. For fish-shell you can add `abbr p portmgr` to `~/.config/fish/config.fish`. The same works for `portseal`, e.g. `alias pz=portseal`.
