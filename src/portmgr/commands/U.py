"""`portmgr U`: major upgrade of a stack's PostgreSQL by dump and restore.

    portmgr U                  upgrade every PostgreSQL service whose image is a newer major
    portmgr U --stop-clients   also stop (and start again) containers of other stacks using it
    portmgr U --status         read-only report of every database service
    portmgr U --prune [--yes]  delete .dbup/ and the old clusters once the new one runs

The old cluster is never written to. Until the new one is verified, a failure
deletes the new cluster and starts the old container again.
"""
import json
import os
import shutil
import sys
from datetime import datetime

import humanfriendly

from portmgr import command_list, command_extra, bcolors, dbup
from portmgr import dbdocker as dd
from portmgr.dbdocker import DbupError
from portmgr.wrapper import runCompose

JOBS = str(max(1, min(4, os.cpu_count() or 1)))
READY_TIMEOUT = 600
DBUP_DIR = '.dbup'
INIT_DONE = 'PostgreSQL init process complete'


def say(msg):
    print(f'  {msg}')


def warn(msg):
    print(f'  {bcolors.WARNING}{msg}{bcolors.ENDC}')


def fail(msg):
    print(f'  {bcolors.FAIL}{msg}{bcolors.ENDC}')


def _size(n):
    return humanfriendly.format_size(n, binary=True)


def _write_private(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(text)


def _user(env):
    return env.get('POSTGRES_USER') or 'postgres'


# --- status ----------------------------------------------------------------------

def _clients(pg, info):
    """(other-stack containers, unmapped IPs, socket clients, running dumps) connected to `pg`."""
    activity = dbup.rows(pg.query(dbup.ACTIVITY_SQL), 3)
    dumps = [r for r in activity if r[1] in ('pg_dump', 'pg_dumpall')]
    remote = {r[0] for r in activity if r[0]}
    local = [r for r in activity if not r[0] and r[1] not in ('pg_dump', 'pg_dumpall')]
    ipmap = {}
    for net in dd.networks(info):
        ipmap.update(dd.network_containers(net))
    named = sorted({ipmap[ip] for ip in remote if ip in ipmap})
    unknown = sorted(ip for ip in remote if ip not in ipmap)
    return named, unknown, local, dumps


def _pg_status(directory, db):
    lines = [f'{db.name} ({db.image}): {db.layout.kind}: {db.layout.message}']
    cid = dd.container_of(directory, db.name)
    if cid is None:
        lines.append('no container')
        return lines
    info = dd.inspect(cid)
    if not dd.is_running(cid):
        lines.append(f'container {cid[:12]} is stopped')
        return lines
    env = dbup.env_dict(info['Config'].get('Env'))
    pg = dd.Pg(cid, _user(env))
    version = pg.query(dbup.VERSION_SQL).strip()
    size = int(pg.query(dbup.SIZE_SQL).strip() or 0)
    free = ''
    if db.layout.mount is not None:
        _, free_kib = dd.probe(db.layout.mount, db.image)
        if free_kib is not None:
            free = f', {_size(free_kib * 1024)} free'
    lines.append(f'running {version}, {_size(size)}{free}')
    if dbup.version_major(version) != db.target.major and dd.image_env(db.image) is not None:
        used = set()
        for name in pg.databases():
            used |= {r[0] for r in dbup.rows(pg.query(dbup.EXTENSIONS_SQL, name), 1)}
        missing = dbup.missing_extensions(used, dd.available_extensions(db.image))
        lines.append('extensions: ' + (f'missing in the new image: {", ".join(missing)}'
                                       if missing else 'all in the new image'))
    named, unknown, local, _ = _clients(pg, info)
    own = set(_own_containers(directory))
    named = [c for c in named if c not in own]
    if named or unknown:
        lines.append('clients from other stacks: ' + ', '.join(named + unknown))
    md5 = [r[0] for r in dbup.rows(pg.query(dbup.MD5_ROLES_SQL), 1)]
    if md5:
        lines.append('md5 password hashes: ' + ', '.join(md5))
    return lines


def _own_containers(directory):
    result = dd._run(dd.compose(directory, 'ps', '-a', '--format', '{{.Name}}'), cwd=directory)
    return result.stdout.split() if result.returncode == 0 else []


def _mariadb_status(directory, name, service):
    image = service.get('image') or ''
    floating = '' if dbup.image_major(image) else ' (floating tag: the next pull may jump a major)'
    kind = 'mysql' if 'mariadb' not in image.lower() else 'mariadb'
    lines = [f'{name} ({image}): {kind}{floating}']
    cid = dd.container_of(directory, name)
    if cid is None or not dd.is_running(cid):
        lines.append('not running')
        return lines
    # Judge by the output, not the exit code: a missing mysql_upgrade_info
    # (MySQL, fresh MariaDB data dirs) must not hide the version.
    out = dd._run(['docker', 'exec', cid, 'sh', '-c',
                   'mariadbd --version 2>/dev/null || mysqld --version 2>/dev/null; '
                   'f=/var/lib/mysql/mysql_upgrade_info; '
                   '[ -r "$f" ] && echo "data dir upgraded by $(cat "$f")"; true'])
    text = ' '.join((out.stdout or '').split()) or '(version unknown)'
    lines.append(f'running {text}')
    return lines


def status(directory):
    config = dd.compose_config(directory)
    if not config:
        fail('could not read the compose config')
        return 1
    found = False
    for db in dd.postgres_services(directory, config):
        found = True
        try:
            lines = _pg_status(directory, db)
        except DbupError as exc:
            lines = [f'{db.name}: {exc}']
        print('  ' + lines[0])
        for line in lines[1:]:
            print('      ' + line)
    for name, service in (config.get('services') or {}).items():
        if dbup.db_type(service.get('image')) == 'mariadb':
            found = True
            try:
                lines = _mariadb_status(directory, name, service)
            except DbupError as exc:
                lines = [f'{name}: {exc}']
            print('  ' + lines[0])
            for line in lines[1:]:
                print('      ' + line)
    if not found:
        say('no database service')
    return 0


# --- upgrade ---------------------------------------------------------------------

class Job:
    """The upgrade of one PostgreSQL service, with what it must undo on failure."""

    def __init__(self, directory, config, db, stamp):
        self.directory = directory
        self.project = config.get('name') or os.path.basename(directory)
        self.db = db
        self.stamp = stamp
        self.env = dbup.env_dict(db.service.get('environment'))
        self.user = _user(self.env)
        self.mount = db.layout.mount
        self.rel = db.layout.rel
        self.top = self.rel.split('/')[0] if self.rel else None
        self.old_started = False
        self.old_stopped = False
        self.restore_name = None
        self.new_created = False
        self.run_dir = None
        self.secret_files = []
        self.settings_diff = []

    @property
    def name(self):
        return self.db.name

    def prepare(self):
        """Every read-only check; nothing is stopped or written except the run dir."""
        db, name = self.db, self.db.name
        if self.mount.type != 'bind':
            raise DbupError(f'{name}: the data is on docker volume {self.mount.source}; '
                            f'U handles bind mounts only')
        if self.rel == '.':
            raise DbupError(f'{name}: PGDATA is the mounted dir itself; the new cluster needs '
                            f'a dir of its own below the mount')
        olds = db.layout.old_clusters()
        inside = [r for r in olds if dbup._under(r, self.top)]
        if inside:
            raise DbupError(f'{name}: old cluster {inside[0]} lies inside {self.top}, '
                            f'where the new one goes')

        self.cid = dd.container_of(self.directory, name)
        if self.cid is None:
            raise DbupError(
                f'{name}: no container. U dumps from the running old one: check out the '
                f'compose file of the old version, run portmgr u, then go back and run U')
        self.info = dd.inspect(self.cid)
        old_env = dbup.env_dict(self.info['Config'].get('Env'))
        if not dd.is_running(self.cid):
            say(f'{name}: starting the stopped old container')
            dd.check(['docker', 'start', self.cid], f'starting {self.cid}')
            self.old_started = True
        self.old = dd.Pg(self.cid, _user(old_env))
        dd.wait_until(self.old.ready, 120, f'{name} to accept connections')

        version = self.old.query(dbup.VERSION_SQL).strip()
        self.old_major = dbup.version_major(version)
        target = db.target.major
        if self.old_major is None or target is None or self.old_major >= target:
            raise DbupError(f'{name}: runs {version}, the image is {target}: nothing to upgrade')
        old_pgdata = old_env.get('PGDATA') or dbup.default_pgdata(self.old_major)
        host = dd.host_dir(self.info, old_pgdata)
        self.old_rel = (dbup.norm_rel(os.path.relpath(host, self.mount.source))
                        if host and dbup._under(host, self.mount.source) else None)
        if self.old_rel not in olds:
            raise DbupError(
                f'{name}: the running container keeps its data in {host or "a volume"}, '
                f'which is not one of the clusters below {self.mount.source} '
                f'({", ".join(sorted(olds))}); U only upgrades a cluster below the new mount')

        size = int(self.old.query(dbup.SIZE_SQL).strip() or 0)
        self.size = size
        _, free_kib = dd.probe(self.mount, db.image)
        if free_kib is not None and free_kib * 1024 < 2 * size:
            raise DbupError(f'{name}: {_size(free_kib * 1024)} free below {self.mount.source}, '
                            f'need {_size(2 * size)} (twice the {_size(size)} of data)')
        free_here = shutil.disk_usage(self.directory).free
        if free_here < size:
            raise DbupError(f'{name}: {_size(free_here)} free for the dump in {self.directory}, '
                            f'need {_size(size)}')

        used = set()
        for dbname in self.old.databases():
            used |= {r[0] for r in dbup.rows(self.old.query(dbup.EXTENSIONS_SQL, dbname), 1)}
        missing = dbup.missing_extensions(used, dd.available_extensions(db.image))
        if missing:
            raise DbupError(f'{name}: {db.image} lacks extensions in use: {", ".join(missing)}')

        md5 = [r[0] for r in dbup.rows(self.old.query(dbup.MD5_ROLES_SQL), 1)]
        md5 = [r for r in md5 if not (r == self.user and self.env.get('POSTGRES_PASSWORD'))]
        method = (self.env.get('POSTGRES_HOST_AUTH_METHOD') or '').lower()
        if md5 and method not in ('md5', 'trust', 'password'):
            raise DbupError(
                f'{name}: roles with an md5 password hash: {", ".join(md5)}. The new cluster '
                f'accepts scram-sha-256 logins only: set POSTGRES_HOST_AUTH_METHOD=md5 for '
                f'the service, or reset those passwords (ALTER ROLE … PASSWORD) first')

        _, _, _, dumps = _clients(self.old, self.info)
        if dumps:
            raise DbupError(f'{name}: a dump is running ({dumps[0][1]}, a backup?); '
                            f'try again when it is done')

        dbup_root = os.path.join(self.directory, DBUP_DIR)
        os.makedirs(dbup_root, mode=0o700, exist_ok=True)
        self.run_dir = os.path.join(dbup_root, f'{self.stamp}-{name}-{self.old_major}to{target}')
        os.makedirs(self.run_dir, mode=0o700)
        self.dump_env = os.path.join(self.run_dir, 'dump.env')
        dump_env = {'PGHOST': '127.0.0.1', 'PGPORT': old_env.get('PGPORT') or '5432',
                    'PGUSER': _user(old_env), 'PGDATABASE': 'postgres', 'HOME': '/tmp'}
        if old_env.get('POSTGRES_PASSWORD'):
            dump_env['PGPASSWORD'] = old_env['POSTGRES_PASSWORD']
        _write_private(self.dump_env, dbup.env_file_text(dump_env))
        self.secret_files.append(self.dump_env)
        dd.check(self._client('psql', '-X', '-At', '-c', 'SELECT 1'),
                 f'{name}: connecting to the old server with the client of {db.image}')
        say(f'{name}: {version} -> {target}, {_size(size)}, data in {self.mount.source}/'
            f'{self.old_rel}, new cluster {self.mount.source}/{self.rel}')

    def _client(self, program, *args):
        """The new image's `program`, in the old container's network namespace
        (so 127.0.0.1 is the old server), writing to the run dir as the caller."""
        return ['docker', 'run', '--rm', '--network', f'container:{self.cid}',
                '--env-file', self.dump_env, '--user', f'{os.getuid()}:{os.getgid()}',
                '-v', f'{self.run_dir}:/dbup', '--entrypoint', program, self.db.image] + list(args)

    def check_clients(self, stop_clients, stopped_clients):
        named, unknown, local, dumps = _clients(self.old, self.info)
        if dumps:
            raise DbupError(f'{self.name}: a dump is running ({dumps[0][1]}); try again later')
        problems = []
        if unknown:
            problems.append(f'connections from {", ".join(unknown)} (no container on its networks)')
        if local:
            problems.append(f'{len(local)} connection(s) over the socket inside the container')
        if named and not stop_clients:
            problems.append(f'containers of other stacks: {", ".join(named)} '
                            f'(--stop-clients stops them and starts them again afterwards)')
        if problems:
            raise DbupError(f'{self.name} still has clients: ' + '; '.join(problems))
        for container in named:
            say(f'{self.name}: stopping client {container}')
            dd.check(['docker', 'stop', container], f'stopping {container}')
            stopped_clients.append(container)
        if named:
            dd.wait_until(lambda: not any(r[0] for r in dbup.rows(
                self.old.query(dbup.ACTIVITY_SQL), 3)), 60, f'{self.name} clients to disconnect')

    def dump(self):
        name = self.name
        self.old_snapshot = self.old.snapshot()
        self.old_settings = self.old.settings()
        say(f'{name}: dumping {len(self.old_snapshot.databases)} database(s) to {self.run_dir}')
        dd.check(self._client('pg_dumpall', '--globals-only', '-f', '/dbup/globals.sql'),
                 f'{name}: pg_dumpall --globals-only')
        self.manifest = {}
        for i, dbname in enumerate(sorted(self.old_snapshot.databases)):
            out = f'db-{i}'
            dd.check(self._client('pg_dump', '-Fd', '-j', JOBS, '-f', f'/dbup/{out}', '-d', dbname),
                     f'{name}: pg_dump {dbname}')
            self.manifest[dbname] = out
        with open(os.path.join(self.run_dir, 'manifest.json'), 'w') as f:
            json.dump({'databases': self.manifest, 'old_major': self.old_major,
                       'new_major': self.db.target.major, 'old_rel': self.old_rel}, f, indent=1)
        with open(os.path.join(self.run_dir, 'globals.sql')) as f:
            globals_sql = f.read()
        _write_private(os.path.join(self.run_dir, 'globals-restore.sql'),
                       dbup.globals_for_restore(globals_sql, self.user))

    def stop_old(self):
        say(f'{self.name}: stopping the old container')
        dd.check(['docker', 'stop', self.cid], f'stopping {self.cid}')
        self.old_stopped = True

    def restore(self):
        name, db = self.name, self.db
        self.restore_name = f'{self.project}-{name}-dbup'
        dd._run(['docker', 'rm', '-f', '-v', self.restore_name])
        restore_env = os.path.join(self.run_dir, 'restore.env')
        _write_private(restore_env, dbup.env_file_text(self.env))
        self.secret_files.append(restore_env)
        say(f'{name}: restoring into {self.mount.source}/{self.rel} with {db.image}')
        self.new_created = True
        # docker would create it root-owned; a server run with `user:` needs the mount's owner
        dd.in_container(db.image, self.mount, dbup.create_script(self.top),
                        f'{name}: creating {self.mount.source}/{self.top}')
        args = (['docker', 'run', '-d', '--name', self.restore_name, '--network', 'none',
                 '--env-file', restore_env] + dbup.run_options(db.service)
                + ['-v', self.mount.spec(sub=self.top), '-v', f'{self.run_dir}:/dbup:ro', db.image]
                + dbup.service_command(db.service))
        dd.check(args, f'{name}: starting the new server')

        def init_done():
            if INIT_DONE in dd.logs(self.restore_name):
                return True
            if not dd.is_running(self.restore_name):
                raise DbupError(f'{name}: the new server stopped during initdb:\n'
                                + dd.logs(self.restore_name, tail=30))
            return False
        dd.wait_until(init_done, READY_TIMEOUT, f'{name}: initdb')
        new = dd.Pg(self.restore_name, self.user, root=True)
        self.new = new
        dd.wait_until(new.ready, READY_TIMEOUT, f'{name}: the new server')

        with open(os.path.join(self.run_dir, 'globals-restore.sql')) as f:
            new.script(f.read(), what='restoring roles')
        if self.env.get('POSTGRES_PASSWORD'):
            new.script(f'ALTER ROLE {dbup.quote_ident(self.user)} PASSWORD '
                       f'{dbup.sql_literal(self.env["POSTGRES_PASSWORD"])};',
                       what='setting the password')
        existing = set(new.databases())
        for dbname in sorted(existing - {'postgres'}):
            new.query(f'DROP DATABASE {dbup.quote_ident(dbname)}')
        for dbname, out in sorted(self.manifest.items()):
            say(f'{name}: restoring {dbname}')
            create = [] if dbname == 'postgres' else ['--create']
            dd.check(['docker', 'exec', '-u', '0', self.restore_name, 'pg_restore', '-U', self.user,
                      '-d', 'postgres', '--exit-on-error', '-j', JOBS] + create + [f'/dbup/{out}'],
                     f'{name}: pg_restore {dbname}')
        say(f'{name}: analyzing')
        dd.check(['docker', 'exec', '-u', '0', self.restore_name, 'vacuumdb', '-U', self.user,
                  '--all', '--analyze-in-stages', '-q'], f'{name}: vacuumdb')

    def verify(self):
        problems = dbup.compare(self.old_snapshot, self.new.snapshot())
        if problems:
            raise DbupError(f'{self.name}: the new cluster differs from the old one:\n    '
                            + '\n    '.join(problems[:40]))
        tables = sum(len(t) for t in self.old_snapshot.tables.values())
        say(f'{self.name}: verified {len(self.old_snapshot.databases)} database(s), '
            f'{tables} table(s), row counts equal')
        self.settings_diff = dbup.settings_diff(self.old_settings,
                                                self.new.settings(dbup.ALL_SETTINGS_SQL))

    def remove_restore_container(self, kill=False):
        if self.restore_name:
            if not kill:
                dd._run(['docker', 'stop', self.restore_name])
            dd._run(['docker', 'rm', '-f', '-v', self.restore_name])

    def rollback(self):
        """Undo this job: drop the new cluster, start the old container again."""
        self.remove_restore_container(kill=True)
        if self.new_created:
            try:
                dd.in_container(self.db.image, self.mount, dbup.remove_script(self.rel),
                                f'deleting {self.mount.source}/{self.rel}')
                say(f'{self.name}: deleted the new cluster {self.mount.source}/{self.rel}')
            except DbupError as exc:
                fail(f'{self.name}: {exc}; delete {self.mount.source}/{self.rel} by hand')
        if self.old_stopped:
            result = dd._run(['docker', 'start', self.cid])
            if result.returncode != 0:
                fail(f'{self.name}: could not start the old container {self.cid}: {dd._err(result)}')
            else:
                say(f'{self.name}: old container running again')

    def forget_secrets(self):
        for path in self.secret_files:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        # a run that failed before dumping leaves nothing worth keeping
        for path in (self.run_dir, os.path.dirname(self.run_dir or '')):
            if path:
                try:
                    os.rmdir(path)
                except OSError:
                    pass


def _running_services(directory):
    out = dd.check(dd.compose(directory, 'ps', '--services', '--status', 'running'),
                   'listing running services', cwd=directory)
    return out.split()


def upgrade(directory, stop_clients):
    config = dd.compose_config(directory)
    if not config:
        fail('could not read the compose config')
        return 1
    dbs = dd.postgres_services(directory, config, pull_missing=True)
    bad = [d for d in dbs if d.layout.blocks_up and d.layout.kind != 'needs-upgrade']
    for d in bad:
        fail(f'{d.name}: {d.layout.message}')
    if bad:
        return 1
    pending = [d for d in dbs if d.layout.kind == 'needs-upgrade']
    if not pending:
        say('no PostgreSQL service needs an upgrade')
        return 0

    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    jobs = [Job(directory, config, d, stamp) for d in pending]
    stopped_services, stopped_clients = [], []
    try:
        for job in jobs:
            job.prepare()
        names = {job.name for job in jobs}
        stopped_services = [s for s in _running_services(directory) if s not in names]
        if stopped_services:
            say('stopping ' + ', '.join(stopped_services))
            dd.check(dd.compose(directory, 'stop', *stopped_services), 'stopping the stack',
                     cwd=directory)
        for job in jobs:
            job.check_clients(stop_clients, stopped_clients)
        for job in jobs:
            job.dump()
            job.stop_old()
            job.restore()
            job.verify()
    except BaseException as exc:  # Ctrl-C and bugs too: never leave the old server stopped
        fail(str(exc) if isinstance(exc, (DbupError, OSError, ValueError))
             else f'{type(exc).__name__}: {exc}')
        for job in reversed(jobs):
            job.rollback()
            job.forget_secrets()
        _start_again(directory, stopped_services, stopped_clients)
        kept = os.path.isdir(os.path.join(directory, DBUP_DIR))
        fail('upgrade failed, the old database is running again'
             + (f'; dumps kept in {DBUP_DIR}/ (portmgr U --prune deletes them)' if kept else ''))
        if not isinstance(exc, Exception):
            raise
        return 1

    for job in jobs:
        job.remove_restore_container()
        job.forget_secrets()
    say('starting the stack on the new cluster')
    rc = runCompose(['up', '-d'])
    for container in stopped_clients:
        dd._run(['docker', 'start', container])
    if rc != 0:
        fail('docker compose up failed. The old cluster is untouched: to go back, revert the '
             'compose change and run portmgr u')
        return 1
    for job in jobs:
        cid = dd.container_of(directory, job.name)
        pg = dd.Pg(cid, job.user)
        try:
            dd.wait_until(pg.ready, 120, f'{job.name} to accept connections')
            version = pg.query(dbup.VERSION_SQL).strip()
        except DbupError as exc:
            fail(f'{exc}. The old cluster is untouched: to go back, revert the compose change '
                 f'and run portmgr u')
            return 1
        say(f'{job.name}: running {version}')
        for setting, old, new in job.settings_diff:
            warn(f'{job.name}: setting {setting} was {old}, is now {new} '
                 f'(carry it over as command: -c {setting}=…)')
    say('done. Old cluster and dumps are kept; once the app works: portmgr U --prune')
    return 0


def _start_again(directory, services, clients):
    if services:
        result = dd._run(dd.compose(directory, 'start', *services), cwd=directory)
        if result.returncode != 0:
            fail(f'could not start {", ".join(services)} again: {dd._err(result)}')
    for container in clients:
        result = dd._run(['docker', 'start', container])
        if result.returncode != 0:
            fail(f'could not start client {container} again: {dd._err(result)}')


# --- prune -----------------------------------------------------------------------

def prune(directory, yes):
    config = dd.compose_config(directory)
    if not config:
        fail('could not read the compose config')
        return 1
    targets = []
    for db in dd.postgres_services(directory, config):
        olds = db.layout.old_clusters()
        if db.layout.kind != 'ok' or not olds:
            continue
        if db.layout.mount.type != 'bind':
            continue
        cid = dd.container_of(directory, db.name)
        if cid is None or not dd.is_running(cid):
            warn(f'{db.name}: not running; prune only once the new cluster runs')
            continue
        info = dd.inspect(cid)
        pg = dd.Pg(cid, _user(dbup.env_dict(info['Config'].get('Env'))))
        if dbup.version_major(pg.query(dbup.VERSION_SQL)) != db.target.major:
            warn(f'{db.name}: the running server is not {db.target.major}; not pruning')
            continue
        targets.append((db, olds))
    dumps = os.path.join(directory, DBUP_DIR)
    has_dumps = os.path.isdir(dumps)
    if not targets and not has_dumps:
        say('nothing to prune')
        return 0
    for db, olds in targets:
        for rel, major in sorted(olds.items()):
            where = db.layout.mount.source + ('' if rel == '.' else '/' + rel)
            extra = f' (everything there except {db.layout.rel.split("/")[0]}/)' if rel == '.' else ''
            say(f'{db.name}: delete old cluster {major} at {where}{extra}')
    if has_dumps:
        say(f'delete the dumps in {dumps}')
    if not yes:
        if not sys.stdin.isatty():
            fail('no terminal to confirm on: add --yes')
            return 1
        if input('  Delete? [y/N] ').strip().lower() not in ('y', 'yes'):
            say('nothing deleted')
            return 0
    for db, olds in targets:
        dd.in_container(db.image, db.layout.mount,
                        dbup.prune_script(olds, db.layout.rel.split('/')[0]),
                        f'{db.name}: deleting the old clusters')
    if has_dumps:
        shutil.rmtree(dumps)
    say('pruned')
    return 0


def func(action):
    directory = action['directory']
    extra = set(command_extra)
    if '--status' in extra:
        return status(directory)
    if '--prune' in extra:
        return prune(directory, '--yes' in extra)
    return upgrade(directory, '--stop-clients' in extra)


command_list['U'] = {
    'hlp': 'Upgrade PostgreSQL to the major of its image by dump/restore '
           '(--status, --stop-clients, --prune [--yes])',
    'ord': 'nrm',
    'fnc': func,
    'args': ('--status', '--stop-clients', '--prune', '--yes'),
}
