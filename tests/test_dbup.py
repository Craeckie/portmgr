"""`portmgr U` and the database guard of `u`: the pure logic in dbup.py, real
fixture trees for the data-dir layouts, and whole runs against a faked docker."""
import json
import os
import re
import subprocess

import pytest

from portmgr import dbdocker, dbup
from portmgr.commands import U, up


# --- pure logic -------------------------------------------------------------------

@pytest.mark.parametrize('image, major', [
    ('postgres:14', 14),
    ('postgres:18-alpine', 18),
    ('postgres:14.5-bookworm@sha256:abc', 14),
    ('docker.io/library/postgres:9.6', 9),
    ('ghcr.io/immich-app/postgres:14-vectorchord0.3.0-pgvectors0.2.0', 14),
    ('registry.example:5000/custom-postgresql:14', 14),
    ('postgres', None),
    ('postgres:latest', None),
    ('prometheuscommunity/postgres-exporter:v0.15.0', None),
    ('postgres-exporter:0.15', None),
])
def test_image_major(image, major):
    assert dbup.image_major(image) == major


def test_target_prefers_env_then_tag():
    t = dbup.target_of('postgres:18', {'PG_MAJOR': '18', 'PGDATA': '/var/lib/postgresql/18/docker'}, {})
    assert (t.major, t.pgdata) == (18, '/var/lib/postgresql/18/docker')
    # image not pulled: inferred from the tag
    assert dbup.target_of('postgres:18-alpine', None, {}).pgdata == '/var/lib/postgresql/18/docker'
    assert dbup.target_of('postgres:16-alpine', None, {}).pgdata == '/var/lib/postgresql/data'
    # PGDATA set in compose wins
    t = dbup.target_of('postgres:17', None, {'PGDATA': '/var/lib/postgresql/17/main/'})
    assert t.pgdata == '/var/lib/postgresql/17/main'


def test_is_postgres_server():
    assert dbup.is_postgres_server('postgis/postgis:16-3.4', {'PG_MAJOR': '16'})
    assert not dbup.is_postgres_server('postgres-exporter:1', {'PATH': '/bin'})
    assert dbup.is_postgres_server('postgres:14', None)
    assert not dbup.is_postgres_server('prometheuscommunity/postgres-exporter:v0.15.0', None)


def test_mounts_of_resolves_named_volumes():
    service = {'volumes': [
        {'type': 'bind', 'source': '/srv/x/db', 'target': '/var/lib/postgresql/'},
        {'type': 'volume', 'source': 'pg', 'target': '/other'},
        {'type': 'volume', 'target': '/anon'},
        {'type': 'tmpfs', 'target': '/tmp'},
    ]}
    mounts = dbup.mounts_of(service, {'pg': {'name': 'proj_pg'}}, 'proj')
    assert [(m.type, m.source, m.target) for m in mounts] == [
        ('bind', '/srv/x/db', '/var/lib/postgresql'), ('volume', 'proj_pg', '/other')]


def test_parse_probe_skips_database_dirs():
    text = ('C\t.\t14\nC\t./base/1\t14\nC\t./base/16384\t14\nC\t./18/docker\t18\n'
            'C\t./x\tgarbage\nD\t123456\n')
    assert dbup.parse_probe(text) == ({'.': 14, '18/docker': 18}, 123456)


def _bind(source, target='/var/lib/postgresql'):
    return dbup.Mount('bind', source, target)


def test_classify_cases():
    t18 = dbup.target_of('postgres:18', None, {})
    up_one = [_bind('/s/db')]
    old_mount = [_bind('/s/db', '/var/lib/postgresql/data')]

    assert dbup.classify(t18, up_one, {'.': 14}).kind == 'needs-upgrade'  # old PGDATA mounted as the dir itself
    assert dbup.classify(t18, up_one, {'14/data': 14}).kind == 'needs-upgrade'  # old mount at <dir>/<major>/data
    assert dbup.classify(t18, up_one, {}).kind == 'fresh'
    done = dbup.classify(t18, up_one, {'.': 14, '18/docker': 18})
    assert done.kind == 'ok' and done.old_clusters() == {'.': 14}
    assert dbup.classify(t18, old_mount, None).kind == 'unmounted'  # tag-only Renovate PR
    assert dbup.classify(t18, [], None).kind == 'no-mount'
    assert dbup.classify(t18, up_one, {'19/docker': 19}).kind == 'newer'

    t19 = dbup.target_of('postgres:19', None, {})
    assert dbup.classify(t19, up_one, {'.': 14, '18/docker': 18}).kind == 'needs-upgrade'

    t14 = dbup.target_of('postgres:14', None, {})
    assert dbup.classify(t14, old_mount, {'.': 14}).kind == 'ok'  # untouched old stack
    t16 = dbup.target_of('postgres:16', None, {})
    assert dbup.classify(t16, old_mount, {'.': 14}).kind == 'same-dir'

    for kind in ('needs-upgrade', 'unmounted', 'same-dir', 'newer', 'unknown'):
        assert dbup.Layout(kind, '').blocks_up
    for kind in ('ok', 'fresh', 'no-mount'):
        assert not dbup.Layout(kind, '').blocks_up


def test_globals_for_restore_drops_only_the_bootstrap_role():
    sql = ('SET default_transaction_read_only = off;\n'
           'CREATE ROLE owner;\n'
           "ALTER ROLE owner WITH SUPERUSER LOGIN PASSWORD 'SCRAM-SHA-256$x';\n"
           'CREATE ROLE "user";\n'
           'CREATE ROLE bridge;\n'
           "ALTER ROLE bridge WITH LOGIN PASSWORD 'SCRAM-SHA-256$y';\n")
    out = dbup.globals_for_restore(sql, 'owner')
    assert 'CREATE ROLE owner;' not in out
    assert 'ALTER ROLE owner' in out and 'CREATE ROLE bridge;' in out
    assert 'CREATE ROLE "user";' not in dbup.globals_for_restore(sql, 'user')


def test_compare_reports_every_difference():
    old = dbup.Snapshot({'app': ('UTF8', 'C', 'C'), 'postgres': ('UTF8', 'C', 'C')},
                        {'app': {'pg_trgm', 'plpgsql'}},
                        {'app': {'public.a': '5', 'public.b': '0'}}, {'app', 'bridge'})
    same = dbup.Snapshot(dict(old.databases), {'app': {'pg_trgm', 'plpgsql'}},
                         {'app': {'public.a': '5', 'public.b': '0'}}, {'app', 'bridge', 'x'})
    assert dbup.compare(old, same) == []
    new = dbup.Snapshot({'app': ('UTF8', 'en_US.utf8', 'C')}, {'app': {'plpgsql'}},
                        {'app': {'public.a': '4'}}, {'app'})
    problems = dbup.compare(old, new)
    assert 'database postgres missing' in problems
    assert any('encoding/collation' in p for p in problems)
    assert 'database app: extensions missing: pg_trgm' in problems
    assert 'app: public.a: 5 rows -> 4' in problems
    assert 'app: public.b: 0 rows -> missing' in problems
    assert 'roles missing: bridge' in problems


def test_settings_diff_ignores_paths():
    old = {'max_connections': '500', 'config_file': '/a', 'shared_buffers': '16384',
           'listen_addresses': '*'}
    new = {'max_connections': '100', 'config_file': '/b', 'shared_buffers': '16384',
           'listen_addresses': '*'}
    assert dbup.settings_diff(old, new) == [('max_connections', '500', '100')]


def test_missing_extensions_and_listing():
    listing = 'plpgsql.control\npg_trgm.control\npg_trgm--1.6.sql\n/usr/x/extension/vector.control\n'
    available = dbup.parse_available_extensions(listing)
    assert available == {'plpgsql', 'pg_trgm', 'vector'}
    assert dbup.missing_extensions({'plpgsql', 'pg_trgm', 'vectors'}, available) == ['vectors']


def test_row_counts_sql():
    assert dbup.row_counts_sql(['public.t', '"odd|name".x']) == (
        "SELECT count(*), 'public.t' FROM public.t UNION ALL "
        "SELECT count(*), '\"odd|name\".x' FROM \"odd|name\".x")
    assert dbup.rows('3\x1f"odd|name".x', 2) == [['3', '"odd|name".x']]
    with pytest.raises(ValueError):
        dbup.rows('a\x1fb', 1)


def test_run_helpers():
    assert dbup.service_command({'command': 'postgres -c "max_connections=500"'}) == [
        'postgres', '-c', 'max_connections=500']
    assert dbup.service_command({'command': ['postgres', '-c', 'x=1']}) == ['postgres', '-c', 'x=1']
    assert dbup.run_options({'user': '999', 'shm_size': '268435456'}) == [
        '--user', '999', '--shm-size', '268435456']
    assert dbup.env_file_text({'B': 'x=y', 'A': '1', 'N': None}) == 'A=1\nB=x=y\n'
    with pytest.raises(ValueError):
        dbup.env_file_text({'K': 'a\nb'})
    assert dbup.Mount('bind', '/s/db', '/var/lib/postgresql').spec(sub='18') == \
        '/s/db/18:/var/lib/postgresql/18'


# --- fixture trees: the layouts on disk ------------------------------------------

def _cluster(path, major):
    """A minimal cluster dir: PG_VERSION, global/, and a database dir with its own PG_VERSION."""
    os.makedirs(os.path.join(path, 'global'), exist_ok=True)
    os.makedirs(os.path.join(path, 'base', '1'), exist_ok=True)
    for p in (path, os.path.join(path, 'base', '1')):
        with open(os.path.join(p, 'PG_VERSION'), 'w') as f:
            f.write(f'{major}\n')


LAYOUTS = {
    # name: (clusters to create, image, expected kind, expected old clusters)
    'old cluster at the mount root': ({'.': 14}, 'postgres:18', 'needs-upgrade', {'.': 14}),
    'old cluster at <major>/data': ({'14/data': 14}, 'postgres:18-alpine',
                                              'needs-upgrade', {'14/data': 14}),
    'old cluster at <major>/docker (18 -> 19)': ({'18/docker': 18}, 'postgres:19', 'needs-upgrade',
                                {'18/docker': 18}),
    'after U': ({'.': 14, '18/docker': 18}, 'postgres:18', 'ok', {'.': 14}),
    'empty': ({}, 'postgres:18', 'fresh', {}),
}


@pytest.mark.parametrize('name', LAYOUTS)
def test_layouts_on_disk(tmp_path, name):
    clusters, image, kind, olds = LAYOUTS[name]
    db = tmp_path / 'db'
    db.mkdir()
    for rel, major in clusters.items():
        _cluster(str(db / rel), major)
    mount = _bind(str(db))
    found, free = dbdocker.probe(mount, image)
    assert found == clusters and free > 0
    layout = dbup.classify(dbup.target_of(image, None, {}), [mount], found)
    assert layout.kind == kind
    assert layout.old_clusters() == olds


def _sh(script, root):
    """Run one of dbup's /m scripts against a real dir."""
    return subprocess.run(['sh', '-c', script.replace('/m', str(root))], check=True,
                          capture_output=True, text=True).stdout


@pytest.mark.parametrize('name', LAYOUTS)
def test_probe_script_matches_local_probe(tmp_path, name):
    clusters = LAYOUTS[name][0]
    for rel, major in clusters.items():
        _cluster(str(tmp_path / rel), major)
    found, free = dbup.parse_probe(_sh(dbup.PROBE_SCRIPT, tmp_path))
    assert found == clusters and free > 0


def test_unreadable_dir_is_probed_in_a_container(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip('root reads 0700 dirs')
    db = tmp_path / 'db'
    _cluster(str(db), 14)
    os.chmod(db, 0)
    calls = []

    def fake(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, 'C\t.\t14\nD\t99\n', '')
    monkeypatch.setattr(dbdocker, '_run', fake)
    try:
        assert dbdocker.probe(_bind(str(db)), 'postgres:18') == ({'.': 14}, 99)
    finally:
        os.chmod(db, 0o700)
    args = calls[0]
    assert args[:3] == ['docker', 'run', '--rm'] and '--network' in args
    assert f'{db}:/m:ro' in args and 'postgres:18' in args


def test_create_script(tmp_path):
    _sh(dbup.create_script('18'), tmp_path)
    assert (tmp_path / '18').is_dir()
    assert (tmp_path / '18').stat().st_uid == tmp_path.stat().st_uid
    (tmp_path / '18' / 'keep').write_text('x')
    _sh(dbup.create_script('18'), tmp_path)  # existing dir: left alone
    assert (tmp_path / '18' / 'keep').exists()


def test_interrupt_rolls_back_and_reraises(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    real = fake.run

    def interrupted(args, input=None, cwd=None):
        if args[:2] == ['docker', 'exec'] and 'pg_restore' in args:
            raise KeyboardInterrupt()
        return real(args, input=input, cwd=cwd)
    monkeypatch.setattr(dbdocker, '_run', interrupted)
    with pytest.raises(KeyboardInterrupt):
        _run_U(monkeypatch, stack_dir)
    assert fake.find('docker', 'start', 'oldcid')
    assert fake.find('docker', 'compose', 'start', 'app')


def test_remove_script_deletes_only_the_new_cluster(tmp_path):
    _cluster(str(tmp_path), 14)
    _cluster(str(tmp_path / '18' / 'docker'), 18)
    _sh(dbup.remove_script('18/docker'), tmp_path)
    assert not (tmp_path / '18').exists()
    assert (tmp_path / 'PG_VERSION').read_text() == '14\n'
    assert (tmp_path / 'base' / '1' / 'PG_VERSION').exists()


def test_remove_script_keeps_a_parent_with_other_content(tmp_path):
    _cluster(str(tmp_path / '18' / 'docker'), 18)
    (tmp_path / '18' / 'note').write_text('x')
    _sh(dbup.remove_script('18/docker'), tmp_path)
    assert (tmp_path / '18' / 'note').exists() and not (tmp_path / '18' / 'docker').exists()


def test_prune_script_root_cluster(tmp_path):
    _cluster(str(tmp_path), 14)
    _cluster(str(tmp_path / '18' / 'docker'), 18)
    _sh(dbup.prune_script({'.': 14}, '18'), tmp_path)
    assert os.listdir(tmp_path) == ['18']
    assert (tmp_path / '18' / 'docker' / 'PG_VERSION').exists()


def test_prune_script_nested_cluster(tmp_path):
    _cluster(str(tmp_path / '14' / 'data'), 14)
    _cluster(str(tmp_path / '18' / 'docker'), 18)
    _sh(dbup.prune_script({'14/data': 14}, '18'), tmp_path)
    assert os.listdir(tmp_path) == ['18']


# --- faked docker ------------------------------------------------------------------

OLD_ENV = ['POSTGRES_USER=app', 'POSTGRES_PASSWORD=secret', 'PGDATA=/var/lib/postgresql/data',
           'PG_MAJOR=14']
NEW_IMAGE_ENV = ['PG_MAJOR=18', 'PGDATA=/var/lib/postgresql/18/docker', 'PATH=/bin']


class FakeDocker:
    """Answers the docker and docker compose calls of U and the guard.

    The old server (container `oldcid`) and the new one (the restore container,
    later `newcid`) answer SQL from `old_sql` / `new_sql`: {constant: output}."""

    def __init__(self, monkeypatch, stack, data, old_rel='.', clients=None):
        self.stack = str(stack)
        self.data = str(data)
        self.calls = []
        self.inputs = []
        self.stopped = set()
        self.up_done = False
        self.clients = clients or {}  # ip -> container name of another stack
        self.config = {
            'name': 'proj',
            'services': {
                'db': {'image': 'postgres:18', 'environment': {
                    'POSTGRES_USER': 'app', 'POSTGRES_PASSWORD': 'secret'},
                    'volumes': [{'type': 'bind', 'source': self.data,
                                 'target': '/var/lib/postgresql'}]},
                'app': {'image': 'example/app:1'},
            },
        }
        host = self.data if old_rel == '.' else os.path.join(self.data, old_rel)
        self.old_info = {'Config': {'Env': OLD_ENV, 'Image': 'postgres:14'},
                         'Mounts': [{'Type': 'bind', 'Source': host,
                                     'Destination': '/var/lib/postgresql/data'}],
                         'NetworkSettings': {'Networks': {'proj_default': {}}}}
        self.old_sql = {
            dbup.VERSION_SQL: '14.15',
            dbup.SIZE_SQL: '1000',
            dbup.LIST_DATABASES_SQL: 'app|UTF8|C|C\npostgres|UTF8|C|C',
            dbup.EXTENSIONS_SQL: 'plpgsql',
            dbup.MD5_ROLES_SQL: '',
            dbup.ACTIVITY_SQL: '',
            dbup.TABLES_SQL: 'public.t',
            dbup.row_counts_sql(['public.t']): '5|public.t',
            dbup.ROLES_SQL: 'app\nbridge',
            dbup.SETTINGS_SQL: 'max_connections|500|configuration file',
        }
        self.new_sql = dict(self.old_sql, **{
            dbup.VERSION_SQL: '18.1',
            dbup.LIST_DATABASES_SQL: 'app|UTF8|C|C\npostgres|UTF8|C|C',
            dbup.ALL_SETTINGS_SQL: 'max_connections|100|configuration file',
        })
        self.extensions = 'plpgsql.control\n'
        monkeypatch.setattr(dbdocker, '_run', self.run)
        monkeypatch.setattr(dbdocker.time, 'sleep', lambda s: None)
        monkeypatch.setattr(U, 'runCompose', self.run_compose)
        dbdocker._image_env_cache.clear()

    def run_compose(self, args):
        self.calls.append(['runCompose'] + list(args))
        self.up_done = True
        return 0

    def ok(self, args, out=''):
        return subprocess.CompletedProcess(args, 0, out, '')

    def sql(self, container, sql):
        return self._sql(container, sql).replace('|', dbup.FIELD_SEP)

    def _sql(self, container, sql):
        table = self.new_sql if container in ('proj-db-dbup', 'newcid') else self.old_sql
        if sql == dbup.ACTIVITY_SQL and container == 'oldcid':
            live = [f'{ip}|bridge|app' for ip, c in self.clients.items() if c not in self.stopped]
            return '\n'.join(live)
        if sql.startswith('DROP DATABASE'):
            return ''
        return table[sql]

    def run(self, args, input=None, cwd=None):
        self.calls.append(list(args))
        if input is not None:
            self.inputs.append(input)
        a = list(args)
        if a[:2] == ['docker', 'compose']:
            sub = a[2:]
            if sub[:1] == ['config']:
                return self.ok(a, json.dumps(self.config))
            if sub[:3] == ['ps', '-a', '-q'] and sub[3:4] in (['wiki-db'], ['books-db']):
                return self.ok(a, f'cid-{sub[3]}\n')
            if sub[:3] == ['ps', '-a', '-q']:
                return self.ok(a, 'newcid\n' if self.up_done else 'oldcid\n')
            if sub[:2] == ['ps', '--services']:
                return self.ok(a, 'db\napp\n')
            if sub[:1] in (['stop'], ['start'], ['pull']):
                return self.ok(a)
            if sub[:1] == ['ps']:
                return self.ok(a, 'proj-db-1\nproj-app-1\n')
            raise AssertionError(f'unexpected compose call {a}')
        if a[:3] == ['docker', 'image', 'inspect']:
            image = a[-1]
            if image == 'postgres:18':
                return self.ok(a, json.dumps(NEW_IMAGE_ENV))
            return subprocess.CompletedProcess(a, 1, '', 'No such image')
        if a[:3] == ['docker', 'inspect', '--format']:
            running = a[-1] not in self.stopped
            return self.ok(a, 'true\n' if running else 'false\n')
        if a[:2] == ['docker', 'inspect']:
            return self.ok(a, json.dumps([self.old_info]))
        if a[:3] == ['docker', 'network', 'inspect']:
            containers = {f'id{i}': {'Name': c, 'IPv4Address': f'{ip}/16'}
                          for i, (ip, c) in enumerate(self.clients.items())}
            return self.ok(a, json.dumps([{'Containers': containers}]))
        if a[:2] == ['docker', 'exec']:
            rest = a[2:]
            while rest[0].startswith('-'):
                rest = rest[2:] if rest[0] == '-u' else rest[1:]
            container, program = rest[0], rest[1]
            if program == 'pg_isready':
                return self.ok(a)
            if program == 'psql':
                if '-c' in rest:
                    return self.ok(a, self.sql(container, rest[rest.index('-c') + 1]))
                return self.ok(a)
            if program in ('pg_restore', 'vacuumdb'):
                return self.ok(a)
            if program == 'sh' and 'mariadbd' in rest[-1]:
                # like the real shell: version printed, but `cat` of a missing
                # mysql_upgrade_info used to decide the exit code
                if container.startswith('cid-wiki'):
                    return subprocess.CompletedProcess(a, 1, 'mariadbd  Ver 11.4.2-MariaDB\n', '')
                return subprocess.CompletedProcess(a, 1, 'mysqld  Ver 8.0.32 for Linux\n', '')
            raise AssertionError(f'unexpected exec {a}')
        if a[:2] == ['docker', 'stop']:
            self.stopped.add(a[2])
            return self.ok(a)
        if a[:2] == ['docker', 'start']:
            self.stopped.discard(a[2])
            return self.ok(a)
        if a[:2] == ['docker', 'rm']:
            return self.ok(a)
        if a[:2] == ['docker', 'logs']:
            return self.ok(a, 'PostgreSQL init process complete; ready for start up.\n')
        if a[:2] == ['docker', 'run']:
            if a[2] == '-d':
                return self.ok(a, 'restorecid\n')
            if dbup.AVAILABLE_EXTENSIONS_SCRIPT in a:
                return self.ok(a, self.extensions)
            if '--entrypoint' in a:
                program = a[a.index('--entrypoint') + 1]
                if program == 'sh':
                    return self.ok(a)
                run_dir = next(v.split(':')[0] for v in a if v.endswith(':/dbup'))
                if program == 'pg_dumpall':
                    with open(os.path.join(run_dir, 'globals.sql'), 'w') as f:
                        f.write('CREATE ROLE app;\nALTER ROLE app WITH SUPERUSER;\n'
                                'CREATE ROLE bridge;\n')
                elif program == 'pg_dump':
                    os.makedirs(os.path.join(run_dir, a[a.index('-f') + 1].split('/')[-1]))
                elif program == 'psql':
                    return self.ok(a, '1\n')
                return self.ok(a)
        raise AssertionError(f'unexpected call {a}')

    def find(self, *prefix):
        return [c for c in self.calls if c[:len(prefix)] == list(prefix)]


@pytest.fixture
def stack(tmp_path):
    stack = tmp_path / 'web'
    data = stack / 'db'
    _cluster(str(data), 14)
    (stack / 'docker-compose.yml').write_text('services:\n  db:\n    image: postgres:18\n')
    return stack, data


def _run_U(monkeypatch, stack_dir, *extra):
    monkeypatch.setattr(U, 'command_extra', list(extra))
    monkeypatch.chdir(stack_dir)
    return U.func({'directory': str(stack_dir), 'relative': 'web'})


def test_upgrade_happy_path(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    assert _run_U(monkeypatch, stack_dir) == 0
    out = capsys.readouterr().out

    # the stack is stopped, the old server dumped with the new image's client, then stopped
    assert fake.find('docker', 'compose', 'stop', 'app')
    dump = fake.find('docker', 'run', '--rm', '--network', 'container:oldcid')
    assert any('pg_dump' in c for c in dump) and any('pg_dumpall' in c for c in dump)
    assert fake.find('docker', 'stop', 'oldcid')
    # the new cluster gets only its own dir; no network
    restore = fake.find('docker', 'run', '-d')[0]
    assert f'{data}/18:/var/lib/postgresql/18' in restore
    assert restore[restore.index('--network') + 1] == 'none'
    assert not any(f'{data}:' in v for v in restore)
    # roles restored without the bootstrap role; its password set over stdin
    assert 'CREATE ROLE app;' not in fake.inputs[0] and 'CREATE ROLE bridge;' in fake.inputs[0]
    assert "ALTER ROLE \"app\" PASSWORD 'secret';" in fake.inputs[1]
    assert not any('secret' in ' '.join(c) for c in fake.calls)
    # POSTGRES_DB-style db dropped before restoring it with --create; postgres restored in place
    assert fake.find('docker', 'exec', '-i', '-u', '0', 'proj-db-dbup', 'psql')
    restores = fake.find('docker', 'exec', '-u', '0', 'proj-db-dbup', 'pg_restore')
    assert len(restores) == 2
    assert sum('--create' in c for c in restores) == 1
    # cutover
    assert ['runCompose', 'up', '-d'] in fake.calls
    assert not fake.find('docker', 'start', 'oldcid')
    assert 'running 18.1' in out
    assert 'max_connections was 500, is now 100' in out
    # dumps kept, secrets gone
    runs = os.listdir(stack_dir / '.dbup')
    assert len(runs) == 1 and runs[0].endswith('-db-14to18')
    files = set(os.listdir(stack_dir / '.dbup' / runs[0]))
    assert {'globals.sql', 'globals-restore.sql', 'manifest.json', 'db-0', 'db-1'} <= files
    assert not files & {'dump.env', 'restore.env'}
    # the old cluster was never written to
    assert (data / 'PG_VERSION').read_text() == '14\n'


def test_row_count_mismatch_rolls_back(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.new_sql[dbup.row_counts_sql(['public.t'])] = '4|public.t'
    assert _run_U(monkeypatch, stack_dir) == 1
    out = capsys.readouterr().out
    assert 'public.t: 5 rows -> 4' in out
    assert 'old database is running again' in out
    rm = [c for c in fake.find('docker', 'run', '--rm', '--network', 'none', '--user', '0')
          if any("rm -rf -- /m/18/docker" in v for v in c)]
    assert rm and f'{data}:/m' in rm[0]
    assert fake.find('docker', 'start', 'oldcid')
    assert fake.find('docker', 'compose', 'start', 'app')
    assert not any(c[0] == 'runCompose' for c in fake.calls)
    run_dir = os.listdir(stack_dir / '.dbup')[0]
    assert not {'dump.env', 'restore.env'} & set(os.listdir(stack_dir / '.dbup' / run_dir))


def test_missing_extension_stops_before_anything_is_touched(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.old_sql[dbup.EXTENSIONS_SQL] = 'plpgsql\nvectors'
    assert _run_U(monkeypatch, stack_dir) == 1
    assert 'lacks extensions in use: vectors' in capsys.readouterr().out
    assert not fake.find('docker', 'compose', 'stop')
    assert not fake.find('docker', 'stop')
    assert not (stack_dir / '.dbup').exists()


def test_md5_roles_need_md5_auth(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.old_sql[dbup.MD5_ROLES_SQL] = 'app\nbridge'
    assert _run_U(monkeypatch, stack_dir) == 1
    out = capsys.readouterr().out
    assert 'md5 password hash: bridge.' in out  # app gets its password from the env
    fake.config['services']['db']['environment']['POSTGRES_HOST_AUTH_METHOD'] = 'md5'
    assert _run_U(monkeypatch, stack_dir) == 0


def test_clients_of_other_stacks(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data, clients={'172.18.0.9': 'bridge-1'})
    assert _run_U(monkeypatch, stack_dir) == 1
    assert 'containers of other stacks: bridge-1' in capsys.readouterr().out
    assert fake.find('docker', 'compose', 'start', 'app')  # stack started again
    assert not fake.find('docker', 'stop', 'oldcid')

    fake = FakeDocker(monkeypatch, stack_dir, data, clients={'172.18.0.9': 'bridge-1'})
    assert _run_U(monkeypatch, stack_dir, '--stop-clients') == 0
    assert fake.find('docker', 'stop', 'bridge-1')
    assert fake.find('docker', 'start', 'bridge-1')


def test_unknown_client_ip_refuses(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.old_sql[dbup.ACTIVITY_SQL] = '10.0.0.5|psql|app'
    fake._sql = lambda c, s: (fake.new_sql if c != 'oldcid' else fake.old_sql)[s]
    assert _run_U(monkeypatch, stack_dir, '--stop-clients') == 1
    assert 'connections from 10.0.0.5' in capsys.readouterr().out


def test_old_container_must_be_below_the_new_mount(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.old_info['Mounts'][0]['Source'] = '/elsewhere/db'
    assert _run_U(monkeypatch, stack_dir) == 1
    assert 'not one of the clusters below' in capsys.readouterr().out


def test_nested_layout(tmp_path, monkeypatch, capsys):
    stack_dir = tmp_path / 'chat'
    data = stack_dir / 'schemas'
    _cluster(str(data / '14' / 'data'), 14)
    (stack_dir / 'docker-compose.yml').write_text('services: {}\n')
    fake = FakeDocker(monkeypatch, stack_dir, data, old_rel='14/data')
    assert _run_U(monkeypatch, stack_dir) == 0
    assert f'{data}/18:/var/lib/postgresql/18' in fake.find('docker', 'run', '-d')[0]


def test_nothing_to_do_when_current(stack, monkeypatch, capsys):
    stack_dir, data = stack
    _cluster(str(data / '18' / 'docker'), 18)
    fake = FakeDocker(monkeypatch, stack_dir, data)
    assert _run_U(monkeypatch, stack_dir) == 0
    assert 'no PostgreSQL service needs an upgrade' in capsys.readouterr().out
    assert not fake.find('docker', 'compose', 'stop')


def test_prune(stack, monkeypatch, capsys):
    stack_dir, data = stack
    _cluster(str(data / '18' / 'docker'), 18)
    (stack_dir / '.dbup' / 'run').mkdir(parents=True)
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.old_sql[dbup.VERSION_SQL] = '18.1'  # the running container is the new one
    monkeypatch.setattr('sys.stdin.isatty', lambda: False)
    assert _run_U(monkeypatch, stack_dir, '--prune') == 1
    assert 'add --yes' in capsys.readouterr().out
    assert (stack_dir / '.dbup').exists()

    assert _run_U(monkeypatch, stack_dir, '--prune', '--yes') == 0
    out = capsys.readouterr().out
    assert 'delete old cluster 14 at' in out and 'everything there except 18/' in out
    prune = [c for c in fake.find('docker', 'run', '--rm', '--network', 'none', '--user', '0')
             if any('! -name 18' in v for v in c)]
    assert prune
    assert not (stack_dir / '.dbup').exists()


def test_prune_refuses_while_the_old_server_runs(stack, monkeypatch, capsys):
    stack_dir, data = stack
    _cluster(str(data / '18' / 'docker'), 18)
    fake = FakeDocker(monkeypatch, stack_dir, data)  # still answers 14.15
    assert _run_U(monkeypatch, stack_dir, '--prune', '--yes') == 0
    assert 'not pruning' in capsys.readouterr().out
    assert not [c for c in fake.calls if any('! -name' in v for v in c)]


def test_status_is_read_only(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data, clients={'172.18.0.9': 'bridge-1'})
    fake.config['services']['wiki-db'] = {'image': 'mariadb'}
    fake.config['services']['books-db'] = {'image': 'mysql/mysql-server'}
    assert _run_U(monkeypatch, stack_dir, '--status') == 0
    out = capsys.readouterr().out
    assert 'db (postgres:18): needs-upgrade' in out
    assert 'running 14.15' in out
    assert 'extensions: all in the new image' in out
    assert 'clients from other stacks: bridge-1' in out
    assert 'wiki-db (mariadb): mariadb (floating tag' in out
    assert 'running mariadbd Ver 11.4.2-MariaDB' in out
    assert 'books-db (mysql/mysql-server): mysql (floating tag' in out
    assert 'running mysqld Ver 8.0.32 for Linux' in out
    assert 'version unknown' not in out
    writes = [c for c in fake.calls if c[:2] in (['docker', 'stop'], ['docker', 'start'])
              or c[:3] in (['docker', 'compose', 'stop'], ['docker', 'compose', 'up'])
              or (c[:2] == ['docker', 'run'] and not any(v.endswith(':ro') for v in c)
                  and dbup.AVAILABLE_EXTENSIONS_SCRIPT not in c)]
    assert writes == []


# --- the guard of u --------------------------------------------------------------------

def _run_u(monkeypatch, stack_dir):
    calls = []
    monkeypatch.setattr(up, 'runCompose', lambda args: calls.append(args) or 0)
    monkeypatch.setattr(up.secrets, 'service_status', lambda d: ('DONE', None))
    monkeypatch.chdir(stack_dir)
    action = {'directory': str(stack_dir), 'relative': 'web'}
    rc = up.func(action)
    up.done(action)
    return rc, calls


def test_u_skips_a_stack_that_needs_U(stack, monkeypatch, capsys):
    stack_dir, data = stack
    FakeDocker(monkeypatch, stack_dir, data)
    rc, calls = _run_u(monkeypatch, stack_dir)
    assert rc == 3 and calls == []
    out = capsys.readouterr().out
    assert 'Skipped web: db: no cluster at 18/docker' in out
    assert 'run portmgr U in web' in out
    up.fin()
    assert 'Not started, database needs portmgr U: web' in capsys.readouterr().out


def test_u_skips_a_tag_only_bump(stack, monkeypatch, capsys):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.config['services']['db']['volumes'][0]['target'] = '/var/lib/postgresql/data'
    rc, calls = _run_u(monkeypatch, stack_dir)
    assert rc == 3 and calls == []
    assert 'PGDATA /var/lib/postgresql/18/docker is on no mount' in capsys.readouterr().out


def test_u_runs_when_the_data_is_current(stack, monkeypatch):
    stack_dir, data = stack
    _cluster(str(data / '18' / 'docker'), 18)
    FakeDocker(monkeypatch, stack_dir, data)
    rc, calls = _run_u(monkeypatch, stack_dir)
    assert rc == 0 and calls == [['up', '-d']]


def test_u_guard_can_be_turned_off(stack, monkeypatch):
    stack_dir, data = stack
    FakeDocker(monkeypatch, stack_dir, data)
    monkeypatch.setenv('PORTMGR_DB_GUARD', 'off')
    rc, calls = _run_u(monkeypatch, stack_dir)
    assert rc == 0 and calls == [['up', '-d']]


def test_u_guard_skips_compose_for_stacks_without_postgres(tmp_path, monkeypatch):
    (tmp_path / 'docker-compose.yml').write_text('services:\n  web:\n    image: nginx\n')

    def no_docker(args, **kwargs):
        raise AssertionError(f'no docker call expected: {args}')
    monkeypatch.setattr(dbdocker, '_run', no_docker)
    rc, calls = _run_u(monkeypatch, tmp_path)
    assert rc == 0 and calls == [['up', '-d']]


def test_u_guard_pulls_a_missing_image(stack, monkeypatch):
    stack_dir, data = stack
    fake = FakeDocker(monkeypatch, stack_dir, data)
    fake.config['services']['db']['image'] = 'postgres:18-alpine'
    rc, _ = _run_u(monkeypatch, stack_dir)
    assert fake.find('docker', 'compose', 'pull', '-q', 'db')
    assert rc == 3  # inferred from the tag: still blocked


def test_U_takes_only_its_words():
    from portmgr.portmgr import ArgvError, split_argv
    from portmgr import command_list
    assert split_argv(['U', '--status'], command_list)[1:] == (['U'], ['--status'])
    with pytest.raises(ArgvError):
        split_argv(['U', '--force'], command_list)
    assert re.match(r'Upgrade PostgreSQL', command_list['U']['hlp'])
