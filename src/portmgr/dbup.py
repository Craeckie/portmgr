"""Pure logic behind `portmgr U` and the database guard of `u`: no docker calls here.

The docker side lives in `dbdocker.py`; this module only turns what it reads
(compose config, image env, cluster dirs found on disk, query output) into
decisions and argument lists, so all of it is testable without a daemon.
"""
import posixpath
import re
import shlex
from dataclasses import dataclass, field

PG_ROOT = '/var/lib/postgresql'
OLD_PGDATA = PG_ROOT + '/data'

_POSTGRES_IMGS = ('postgres', 'postgresql')
_MARIADB_IMGS = ('mariadb', 'mysql')


def db_type(image):
    """'postgres', 'mariadb' or None, guessed from an image name."""
    img = (image or '').lower()
    if any(k in img for k in _POSTGRES_IMGS):
        return 'postgres'
    if any(k in img for k in _MARIADB_IMGS):
        return 'mariadb'
    return None


def env_dict(env):
    """A compose/docker environment as a dict: list form ('K=V') or dict form."""
    if isinstance(env, list):
        return dict(e.split('=', 1) if '=' in e else (e, None) for e in env)
    return dict(env or {})


def image_tag(image):
    """The tag of an image reference, '' if it has none (digest ignored)."""
    ref = (image or '').split('@', 1)[0]
    last = ref.rsplit('/', 1)[-1]
    return last.split(':', 1)[1] if ':' in last else ''


def image_major(image):
    """The major version at the start of an image tag (`18-alpine` -> 18), or None."""
    m = re.match(r'(\d+)', image_tag(image))
    if not m:
        return None
    major = int(m.group(1))
    return major if major >= 9 else None


def version_major(text):
    """Major of a version string as PostgreSQL prints it: '14' / '14.15' -> 14, '9.6' -> 9."""
    m = re.match(r'\s*(\d+)', text or '')
    return int(m.group(1)) if m else None


def default_pgdata(major):
    """PGDATA of the official image for a major: 18+ keeps it below a versioned dir."""
    if major is not None and major >= 18:
        return f'{PG_ROOT}/{major}/docker'
    return OLD_PGDATA


def is_postgres_server(image, image_env):
    """Whether a service runs a PostgreSQL server. With the image's env at hand
    (it is pulled) that is `PG_MAJOR` in it, as in every image built on the official
    one; without it, a postgres-like name with a numeric tag (so not `postgres-exporter`)."""
    if image_env is not None:
        return 'PG_MAJOR' in image_env
    return db_type(image) == 'postgres' and image_major(image) is not None


@dataclass
class Target:
    image: str
    major: int | None
    pgdata: str


def target_of(image, image_env, service_env):
    """What a service will run: major from the image env (PG_MAJOR) or the tag,
    PGDATA from the service env, the image env, or the official default."""
    image_env = image_env or {}
    major = version_major(image_env.get('PG_MAJOR')) or image_major(image)
    pgdata = (service_env or {}).get('PGDATA') or image_env.get('PGDATA') or default_pgdata(major)
    return Target(image, major, posixpath.normpath(pgdata))


@dataclass
class Mount:
    type: str  # 'bind' or 'volume'
    source: str  # host path, or the docker volume name
    target: str

    def spec(self, sub='.', container_target=None, read_only=False):
        """`-v` argument mounting `sub` of this mount (bind only for sub != '.')."""
        source = self.source if sub == '.' else posixpath.join(self.source, sub)
        target = container_target or (self.target if sub == '.' else posixpath.join(self.target, sub))
        return f'{source}:{target}' + (':ro' if read_only else '')


def mounts_of(service, top_volumes=None, project=None):
    """The bind and volume mounts of a service from `docker compose config --format json`."""
    result = []
    top_volumes = top_volumes or {}
    for vol in service.get('volumes') or []:
        if not isinstance(vol, dict) or vol.get('type') not in ('bind', 'volume'):
            continue
        source = vol.get('source')
        target = vol.get('target')
        if not source or not target:
            continue  # anonymous volume: not persistent, nothing to protect
        if vol['type'] == 'volume':
            source = (top_volumes.get(source) or {}).get('name') or (
                f'{project}_{source}' if project else source)
        result.append(Mount(vol['type'], source, posixpath.normpath(target)))
    return result


def _under(path, parent):
    return path == parent or path.startswith(parent.rstrip('/') + '/')


def data_mount(mounts, pgdata):
    """(mount, rel) of the mount that holds PGDATA, rel being PGDATA relative
    to the mount target ('.' if equal); (None, None) if no mount holds it."""
    best = None
    for m in mounts:
        if _under(pgdata, m.target) and (best is None or len(m.target) > len(best.target)):
            best = m
    if best is None:
        return None, None
    return best, posixpath.relpath(pgdata, best.target)


def pg_mounts(mounts):
    """Mounts at or below /var/lib/postgresql."""
    return [m for m in mounts if _under(m.target, PG_ROOT)]


# --- probing a data dir --------------------------------------------------------

# Every PG_VERSION up to three levels deep (root, 14/data, 18/docker) plus the free
# space; run in a throwaway container with the data dir mounted read-only at /m.
PROBE_SCRIPT = (
    'cd /m || exit 0; '
    'find . -maxdepth 3 -name PG_VERSION -type f | while read -r f; do '
    'printf "C\\t%s\\t%s\\n" "${f%/PG_VERSION}" "$(head -c 16 "$f" | head -n 1)"; done; '
    'printf "D\\t%s\\n" "$(df -Pk /m | tail -n 1 | awk \'{print $4}\')"'
)

# base/<oid>/PG_VERSION inside a cluster is not a cluster of its own
_DB_DIR = re.compile(r'(^|/)base/\d+$')


def norm_rel(path):
    """'./14/data' -> '14/data', '.' / './' / '' -> '.'."""
    path = posixpath.normpath(path or '.')
    return '.' if path in ('', '.') else path


def parse_probe(text):
    """({rel dir: major}, free KiB or None) from the output of PROBE_SCRIPT."""
    clusters, free = {}, None
    for line in (text or '').splitlines():
        parts = line.split('\t')
        if parts[0] == 'C' and len(parts) >= 3:
            rel = norm_rel(parts[1])
            major = version_major(parts[2])
            if major is not None and not _DB_DIR.search(rel):
                clusters[rel] = major
        elif parts[0] == 'D' and len(parts) >= 2 and parts[1].strip().isdigit():
            free = int(parts[1].strip())
    return clusters, free


@dataclass
class Layout:
    """Where a service's data stands against its compose config.

    kind: 'ok' (the cluster at PGDATA matches the image), 'fresh' (no cluster
    anywhere: the image initialises one), 'no-mount' (no mount below
    /var/lib/postgresql: nothing persisted, nothing to protect), 'needs-upgrade'
    (no cluster at PGDATA, an older one beside it: `U` moves the data),
    'unmounted' (PGDATA is on no mount, while one is mounted below
    /var/lib/postgresql: the data would land in an anonymous volume),
    'same-dir' (the cluster at PGDATA is another major: dump/restore needs a new dir),
    'newer' (only a newer cluster beside it: a downgrade), 'unknown' (the data dir
    could not be read)."""
    kind: str
    message: str
    mount: Mount | None = None
    rel: str | None = None
    clusters: dict = field(default_factory=dict)

    @property
    def blocks_up(self):
        return self.kind in ('needs-upgrade', 'unmounted', 'same-dir', 'newer', 'unknown')

    def old_clusters(self):
        """{rel: major} of the clusters other than the one at PGDATA."""
        return {r: v for r, v in self.clusters.items() if r != self.rel}


def classify(target, mounts, clusters):
    """The Layout of a service. `clusters` is parse_probe()'s dict for the data
    mount (None when PGDATA is on no mount)."""
    mount, rel = data_mount(mounts, target.pgdata)
    if mount is None:
        below = pg_mounts(mounts)
        if not below:
            return Layout('no-mount', 'no data mount')
        where = ', '.join(f'{m.source}:{m.target}' for m in below)
        return Layout('unmounted',
                      f'PGDATA {target.pgdata} is on no mount ({where}); '
                      f'mount the data dir at {PG_ROOT} instead (one level up)')
    clusters = dict(clusters or {})
    here = clusters.get(rel)
    if here is not None:
        if target.major is None or here == target.major:
            return Layout('ok', f'cluster {here} at {rel}', mount, rel, clusters)
        return Layout('same-dir',
                      f'the cluster at PGDATA ({rel}) is {here}, the image is {target.major}; '
                      f'dump/restore needs the new cluster in another dir: use an image with a '
                      f'versioned PGDATA (18+) and mount the data dir at {PG_ROOT}',
                      mount, rel, clusters)
    others = {r: v for r, v in clusters.items() if r != rel}
    if not others:
        return Layout('fresh', 'no cluster yet', mount, rel, clusters)
    listing = ', '.join(f'{v} at {r}' for r, v in sorted(others.items()))
    if target.major is not None and all(v > target.major for v in others.values()):
        return Layout('newer', f'only a newer cluster ({listing}); a downgrade is not supported',
                      mount, rel, clusters)
    return Layout('needs-upgrade',
                  f'no cluster at {rel} for {target.major}, old cluster {listing}',
                  mount, rel, clusters)


# --- SQL -----------------------------------------------------------------------

def sql_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def quote_ident(name):
    return '"' + name.replace('"', '""') + '"'


def globals_for_restore(sql, bootstrap_user):
    """`pg_dumpall --globals-only` output without the CREATE ROLE of the user the
    new cluster's initdb already created (it would fail with ON_ERROR_STOP)."""
    skip = {f'CREATE ROLE {bootstrap_user};', f'CREATE ROLE {quote_ident(bootstrap_user)};'}
    return ''.join(line for line in sql.splitlines(keepends=True) if line.strip() not in skip)


LIST_DATABASES_SQL = (
    "SELECT datname, pg_encoding_to_char(encoding), datcollate, datctype "
    "FROM pg_database WHERE datallowconn AND NOT datistemplate ORDER BY datname")
SIZE_SQL = "SELECT coalesce(sum(pg_database_size(datname)), 0) FROM pg_database"
VERSION_SQL = "SHOW server_version"
EXTENSIONS_SQL = "SELECT extname FROM pg_extension ORDER BY extname"
ROLES_SQL = "SELECT rolname FROM pg_roles WHERE rolname !~ '^pg_' ORDER BY rolname"
MD5_ROLES_SQL = "SELECT rolname FROM pg_authid WHERE rolpassword LIKE 'md5%' ORDER BY rolname"
TABLES_SQL = (
    "SELECT quote_ident(n.nspname) || '.' || quote_ident(c.relname) "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema') "
    "AND n.nspname !~ '^pg_(toast|temp)' ORDER BY 1")


def row_counts_sql(tables):
    """One statement with the exact row count of each table (names as TABLES_SQL
    quotes them): rows of (count, name)."""
    return ' UNION ALL '.join(f'SELECT count(*), {sql_literal(t)} FROM {t}' for t in tables)


SETTINGS_SQL = ("SELECT name, setting, source FROM pg_settings "
                "WHERE source NOT IN ('default', 'override', 'client', 'session') ORDER BY name")
ALL_SETTINGS_SQL = "SELECT name, setting, source FROM pg_settings ORDER BY name"
ACTIVITY_SQL = (
    "SELECT coalesce(host(client_addr), ''), coalesce(application_name, ''), "
    "coalesce(datname, '') FROM pg_stat_activity "
    "WHERE pid <> pg_backend_pid() AND backend_type = 'client backend'")

# settings that differ between two clusters by construction
_SETTINGS_IGNORED = re.compile(
    r'^(data_directory|config_file|hba_file|ident_file|external_pid_file|'
    r'server_version(_num)?|transaction_.*|application_name|.*_file)$')


FIELD_SEP = '\x1f'  # psql -F: a byte no name or setting contains


def rows(text, width=None):
    """psql -At -F FIELD_SEP output as lists of fields."""
    result = []
    for line in (text or '').splitlines():
        if not line:
            continue
        parts = line.split(FIELD_SEP)
        if width is not None and len(parts) != width:
            raise ValueError(f'expected {width} fields, got {len(parts)}: {line!r}')
        result.append(parts)
    return result


def settings_diff(old, new):
    """[(name, old, new)] for every non-default setting of the old cluster that the
    new one does not have. old/new: {name: setting}; old holds only non-default ones."""
    diff = []
    for name, value in sorted(old.items()):
        if _SETTINGS_IGNORED.match(name):
            continue
        if new.get(name) != value:
            diff.append((name, value, new.get(name)))
    return diff


@dataclass
class Snapshot:
    """What `U` compares between the old and the new cluster."""
    databases: dict = field(default_factory=dict)  # name -> (encoding, collate, ctype)
    extensions: dict = field(default_factory=dict)  # db -> set
    tables: dict = field(default_factory=dict)  # db -> {table: count}
    roles: set = field(default_factory=set)


def compare(old, new):
    """Differences between two Snapshots, as readable lines; [] when they agree."""
    problems = []
    for db in sorted(set(old.databases) | set(new.databases)):
        if db not in new.databases:
            problems.append(f'database {db} missing')
            continue
        if db not in old.databases:
            problems.append(f'database {db} is new')
            continue
        if old.databases[db] != new.databases[db]:
            problems.append(f'database {db}: encoding/collation {old.databases[db]} '
                            f'-> {new.databases[db]}')
        missing_ext = old.extensions.get(db, set()) - new.extensions.get(db, set())
        if missing_ext:
            problems.append(f'database {db}: extensions missing: {", ".join(sorted(missing_ext))}')
        old_t, new_t = old.tables.get(db, {}), new.tables.get(db, {})
        for table in sorted(set(old_t) | set(new_t)):
            if old_t.get(table) != new_t.get(table):
                problems.append(f'{db}: {table}: {old_t.get(table, "missing")} rows '
                                f'-> {new_t.get(table, "missing")}')
    missing_roles = old.roles - new.roles
    if missing_roles:
        problems.append(f'roles missing: {", ".join(sorted(missing_roles))}')
    return problems


def missing_extensions(used, available):
    """Extensions in use (any db) that the new image doesn't ship."""
    return sorted(set(used) - set(available) - {'plpgsql'})


def parse_available_extensions(text):
    """Extension names from a listing of `<sharedir>/extension` (*.control files)."""
    names = set()
    for line in (text or '').split():
        base = posixpath.basename(line.strip())
        if base.endswith('.control'):
            names.add(base[:-len('.control')])
    return names


AVAILABLE_EXTENSIONS_SCRIPT = (
    'd="$(pg_config --sharedir 2>/dev/null)/extension"; '
    'if [ -d "$d" ]; then ls "$d"; '
    'else find / -xdev -path "*/extension/*.control" 2>/dev/null; fi')


# --- argument lists ------------------------------------------------------------

def create_script(top):
    """Shell script that creates /m/<top> owned like /m (the mount), if missing."""
    path = shlex.quote('/m/' + top)
    return f'[ -e {path} ] || {{ mkdir {path} && chown "$(stat -c %u:%g /m)" {path}; }}'


def remove_script(rel):
    """Shell script that deletes the new cluster `rel` below /m, and its parent
    dirs up to the mount if they are left empty. Never touches anything else."""
    parts = rel.split('/')
    lines = [f'rm -rf -- {shlex.quote("/m/" + rel)}']
    for i in range(len(parts) - 1, 0, -1):
        lines.append(f'rmdir -- {shlex.quote("/m/" + "/".join(parts[:i]))} 2>/dev/null')
    return '; '.join(lines) + '; true'


def prune_script(old_rels, keep_top):
    """Shell script that deletes the old clusters below /m. A cluster at the mount
    root is deleted entry by entry, keeping `keep_top` (the dir of the new one)."""
    lines = []
    for rel in sorted(old_rels):
        if rel == '.':
            lines.append(
                f'find /m -mindepth 1 -maxdepth 1 ! -name {shlex.quote(keep_top)} '
                f'-exec rm -rf -- {{}} +')
        else:
            lines.append(f'rm -rf -- {shlex.quote("/m/" + rel)}')
            parts = rel.split('/')
            for i in range(len(parts) - 1, 0, -1):
                lines.append(f'rmdir -- {shlex.quote("/m/" + "/".join(parts[:i]))} 2>/dev/null')
    return '; '.join(lines) + '; true'


def run_options(service):
    """`docker run` options that keep the server as compose would start it:
    user, shm size. (command is passed separately, as arguments.)"""
    opts = []
    if service.get('user'):
        opts += ['--user', str(service['user'])]
    if service.get('shm_size'):
        opts += ['--shm-size', str(service['shm_size'])]
    return opts


def service_command(service):
    """The service's command as a list (compose config gives a list or a string)."""
    cmd = service.get('command')
    if not cmd:
        return []
    return shlex.split(cmd) if isinstance(cmd, str) else [str(c) for c in cmd]


def env_file_text(env):
    """Contents of a `docker run --env-file` for a resolved environment dict."""
    lines = []
    for key, value in sorted(env.items()):
        if value is None:
            continue
        if '\n' in str(value):
            raise ValueError(f'{key} contains a newline; --env-file cannot carry it')
        lines.append(f'{key}={value}\n')
    return ''.join(lines)
