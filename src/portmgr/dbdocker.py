"""The docker side of `portmgr U` and the database guard of `u`.

Every subprocess goes through `_run`, so tests replace that one function.
Decisions are made in `dbup.py`.
"""
import json
import os
import posixpath
import subprocess
import time
from dataclasses import dataclass

from portmgr import dbup
from portmgr.runlog import flush_output


class DbupError(Exception):
    """A step of `U` (or a guard check) that failed; the message says which."""


def _run(args, input=None, cwd=None):
    """Run a command with text input/output captured."""
    flush_output()
    return subprocess.run(args, input=input, capture_output=True, text=True, cwd=cwd)


def _err(result):
    text = ' | '.join(o.strip() for o in (result.stderr, result.stdout) if o and o.strip())
    return f'exit {result.returncode}: {text[-600:] or "(no output)"}'


def check(args, what, **kwargs):
    """Run a command; its stdout, or DbupError naming `what` on failure."""
    result = _run(args, **kwargs)
    if result.returncode != 0:
        raise DbupError(f'{what} failed ({_err(result)})')
    return result.stdout


def compose(directory, *args):
    base = ['docker', 'compose']
    if os.environ.get('PORTMGR_IN_SCRIPT', '').lower() == 'true':
        base += ['--ansi', 'never']
    return base + list(args)


def compose_config(directory, interpolate=True):
    """The stack's `docker compose config --format json` as a dict ({} on failure)."""
    args = compose(directory, 'config', '--format', 'json')
    if not interpolate:
        args.append('--no-interpolate')
    result = _run(args, cwd=directory)
    if result.returncode != 0:
        return {}
    try:
        return json.loads(result.stdout)
    except ValueError:
        return {}


def compose_services(directory, interpolate=True):
    return compose_config(directory, interpolate).get('services') or {}


_image_env_cache = {}


def image_env(image):
    """The image's Config.Env as a dict, or None if the image isn't there locally."""
    if image in _image_env_cache:
        return _image_env_cache[image]
    result = _run(['docker', 'image', 'inspect', '--format', '{{json .Config.Env}}', image])
    if result.returncode != 0:
        return None
    try:
        env = dbup.env_dict(json.loads(result.stdout) or [])
    except ValueError:
        return None
    _image_env_cache[image] = env
    return env


def _local_clusters(root):
    """{rel: major} below a host dir, read directly; raises PermissionError when
    a dir can't be read (cluster dirs are 0700, owned by the postgres uid)."""
    clusters = {}
    if not os.path.isdir(root):
        return clusters

    def visit(path, depth):
        version = os.path.join(path, 'PG_VERSION')
        if os.path.isfile(version):
            with open(version) as f:
                major = dbup.version_major(f.read(16))
            rel = dbup.norm_rel(os.path.relpath(path, root))
            if major is not None and not dbup._DB_DIR.search(rel):
                clusters[rel] = major
        if depth >= 2:
            return
        with os.scandir(path) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    visit(entry.path, depth + 1)

    visit(root, 0)
    return clusters


def probe(mount, image):
    """({rel: major}, free KiB or None) for a data mount. A bind mount is read
    directly when possible, else (and for volumes) in a throwaway container of
    `image`, mounted read-only and without network."""
    if mount.type == 'bind':
        if not os.path.exists(mount.source):
            return {}, None
        try:
            clusters = _local_clusters(mount.source)
            usage = os.statvfs(mount.source)
            return clusters, usage.f_bavail * usage.f_frsize // 1024
        except PermissionError:
            pass
    out = check(['docker', 'run', '--rm', '--network', 'none', '--user', '0',
                 '--entrypoint', 'sh', '-v', mount.spec(container_target='/m', read_only=True),
                 image, '-c', dbup.PROBE_SCRIPT],
                f'reading {mount.source} in a {image} container')
    return dbup.parse_probe(out)


@dataclass
class DbService:
    name: str
    service: dict
    image: str
    target: dbup.Target
    layout: dbup.Layout
    mounts: list


def _candidate(image):
    img = (image or '').lower()
    return dbup.db_type(img) == 'postgres' or 'postgis' in img


def postgres_services(directory, config=None, pull_missing=False):
    """DbService for every PostgreSQL server of a stack. With pull_missing, an
    image that isn't there yet is pulled first (its env says where PGDATA is)."""
    config = config if config is not None else compose_config(directory)
    project = config.get('name')
    top_volumes = config.get('volumes') or {}
    found = []
    for name, service in (config.get('services') or {}).items():
        image = service.get('image') or ''
        if not _candidate(image):
            continue
        env = image_env(image)
        if env is None and pull_missing:
            _run(compose(directory, 'pull', '-q', name), cwd=directory)
            env = image_env(image)
        if not dbup.is_postgres_server(image, env):
            continue
        target = dbup.target_of(image, env, dbup.env_dict(service.get('environment')))
        mounts = dbup.mounts_of(service, top_volumes, project)
        mount, _ = dbup.data_mount(mounts, target.pgdata)
        clusters = None
        if mount is not None:
            try:
                clusters, _ = probe(mount, image)
            except DbupError as exc:
                layout = dbup.Layout('unknown', f'could not read the data dir: {exc}', mount)
                found.append(DbService(name, service, image, target, layout, mounts))
                continue
        layout = dbup.classify(target, mounts, clusters)
        found.append(DbService(name, service, image, target, layout, mounts))
    return found


# --- containers ------------------------------------------------------------------

def container_of(directory, service):
    """The id of the service's container (running or stopped), or None."""
    out = check(compose(directory, 'ps', '-a', '-q', service), f'listing {service}',
                cwd=directory)
    ids = out.split()
    return ids[0] if ids else None


def inspect(container):
    out = check(['docker', 'inspect', container], f'inspecting {container}')
    data = json.loads(out)
    return data[0] if isinstance(data, list) else data


def is_running(container):
    result = _run(['docker', 'inspect', '--format', '{{.State.Running}}', container])
    return result.returncode == 0 and result.stdout.strip() == 'true'


def host_dir(info, path):
    """The host path behind a container path, from `docker inspect` Mounts (bind only)."""
    best = None
    for m in info.get('Mounts') or []:
        dest = m.get('Destination') or ''
        if dbup._under(path, dest) and (best is None or len(dest) > len(best['Destination'])):
            best = m
    if best is None or best.get('Type') != 'bind':
        return None
    return posixpath.normpath(posixpath.join(best['Source'], posixpath.relpath(path, best['Destination'])))


def networks(info):
    return list(((info.get('NetworkSettings') or {}).get('Networks') or {}).keys())


def network_containers(network):
    """{ip: container name} of a docker network."""
    result = _run(['docker', 'network', 'inspect', network])
    if result.returncode != 0:
        return {}
    data = json.loads(result.stdout)
    data = data[0] if isinstance(data, list) else data
    ips = {}
    for c in (data.get('Containers') or {}).values():
        ip = (c.get('IPv4Address') or '').split('/')[0]
        if ip:
            ips[ip] = c.get('Name')
        ip6 = (c.get('IPv6Address') or '').split('/')[0]
        if ip6:
            ips[ip6] = c.get('Name')
    return ips


class Pg:
    """psql inside a container, over its unix socket."""

    def __init__(self, container, user, root=False):
        self.container = container
        self.user = user
        self.root = root

    def _exec(self):
        return ['docker', 'exec', '-i'] + (['-u', '0'] if self.root else []) + [self.container]

    def query(self, sql, db='postgres'):
        out = check(self._exec() + ['psql', '-X', '-q', '-U', self.user, '-d', db, '-At',
                                    '-F', dbup.FIELD_SEP, '-v', 'ON_ERROR_STOP=1', '-c', sql],
                    f'query on {self.container} ({db})')
        return out

    def script(self, sql, db='postgres', what='psql script'):
        """Run SQL fed on stdin (keeps secrets off the command line)."""
        return check(self._exec() + ['psql', '-X', '-q', '-U', self.user, '-d', db,
                                     '-v', 'ON_ERROR_STOP=1', '-f', '-'],
                     f'{what} on {self.container}', input=sql)

    def ready(self):
        result = _run(self._exec() + ['pg_isready', '-q', '-U', self.user, '-d', 'postgres'])
        return result.returncode == 0

    def databases(self):
        return {r[0]: tuple(r[1:4]) for r in dbup.rows(self.query(dbup.LIST_DATABASES_SQL), 4)}

    def snapshot(self):
        snap = dbup.Snapshot()
        snap.databases = self.databases()
        for db in snap.databases:
            snap.extensions[db] = {r[0] for r in dbup.rows(self.query(dbup.EXTENSIONS_SQL, db), 1)}
            tables = [r[0] for r in dbup.rows(self.query(dbup.TABLES_SQL, db), 1)]
            snap.tables[db] = ({r[1]: r[0] for r in dbup.rows(
                self.query(dbup.row_counts_sql(tables), db), 2)} if tables else {})
        snap.roles = {r[0] for r in dbup.rows(self.query(dbup.ROLES_SQL), 1)}
        return snap

    def settings(self, sql=dbup.SETTINGS_SQL):
        return {r[0]: r[1] for r in dbup.rows(self.query(sql), 3)}


def wait_until(test, timeout, what, interval=1.0):
    deadline = time.monotonic() + timeout
    while True:
        if test():
            return
        if time.monotonic() >= deadline:
            raise DbupError(f'timed out after {timeout}s waiting for {what}')
        time.sleep(interval)


def logs(container, tail=None):
    args = ['docker', 'logs'] + (['--tail', str(tail)] if tail else []) + [container]
    result = _run(args)
    return (result.stdout or '') + (result.stderr or '')


def available_extensions(image):
    out = check(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sh', image,
                 '-c', dbup.AVAILABLE_EXTENSIONS_SCRIPT],
                f'listing the extensions of {image}')
    return dbup.parse_available_extensions(out)


def in_container(image, mount, script, what):
    """Run a shell script as root in a throwaway `image` container with `mount` at /m."""
    return check(['docker', 'run', '--rm', '--network', 'none', '--user', '0',
                  '--entrypoint', 'sh', '-v', mount.spec(container_target='/m'),
                  image, '-c', script], what)


# --- the guard of `u` ------------------------------------------------------------

GUARD_ENV = 'PORTMGR_DB_GUARD'
_GUARD_WORDS = ('postgres', 'postgis', 'include', 'extends')


def _might_have_postgres(directory):
    """Cheap pre-check on the compose file text, so `u` across a whole tree only
    asks compose about stacks that can hold a PostgreSQL service."""
    from portmgr.wrapper import _composeFile
    path = _composeFile(directory)
    if path is None:
        return True
    try:
        with open(path) as f:
            text = f.read().lower()
    except OSError:
        return True
    return any(word in text for word in _GUARD_WORDS)


def guard(directory):
    """[(service, Layout)] of the PostgreSQL services that `docker compose up`
    must not touch yet; [] when the stack can come up. Off with PORTMGR_DB_GUARD=off."""
    if os.environ.get(GUARD_ENV, '').lower() in ('0', 'off', 'false', 'no'):
        return []
    if not _might_have_postgres(directory):
        return []
    config = compose_config(directory)
    if not config:
        return []  # compose up reports its own error
    return [(d.name, d.layout) for d in postgres_services(directory, config, pull_missing=True)
            if d.layout.blocks_up]
