import json
import os
import re
from contextlib import contextmanager
from subprocess import run, check_output

import yaml

from portmgr.runlog import flush_output

# Holds only the build sections of a stack; written next to the compose file so
# relative paths, .env and the project name resolve as they do for the original.
BUILD_FILE = '.portmgr-build.yml'
BUILD_KEYS = ('build', 'image', 'platform')
# per-service build timeout for `r`; read by portmgr, never written to the build file
TIMEOUT_KEY = 'x-portmgr-build-timeout'
DEFAULT_BUILD_TIMEOUT = 1200
# <registry>=<push address>: where `r` pushes when pulls and pushes have different addresses
PUSH_REGISTRY_ENV = 'PORTMGR_PUSH_REGISTRY'
_DURATION = re.compile(r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?')


def parse_duration(value):
    """Seconds from `3600`, `90s`, `60m`, `1h30m`; None unless it is a positive duration."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.isdigit():
        seconds = int(text)
    else:
        match = _DURATION.fullmatch(text)
        if not text or not match:
            return None
        h, m, s = (int(g or 0) for g in match.groups())
        seconds = h * 3600 + m * 60 + s
    return seconds if seconds > 0 else None


def build_timeout(name, service):
    """The build timeout of one service in seconds: its TIMEOUT_KEY, else
    PORTMGR_BUILD_TIMEOUT, else 20 minutes. An invalid value is reported and skipped."""
    for source, value in ((f'{name}: {TIMEOUT_KEY}', service.get(TIMEOUT_KEY)),
                          ('PORTMGR_BUILD_TIMEOUT', os.environ.get('PORTMGR_BUILD_TIMEOUT'))):
        if value is None or value == '':
            continue
        seconds = parse_duration(value)
        if seconds is not None:
            return seconds
        print(f'Warning: {source}={value!r} is not a duration (e.g. 3600, 60m, 1h30m), ignored')
    return DEFAULT_BUILD_TIMEOUT


class _Reset:
    """Value of a `!reset` tag: the key counts as not set."""


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that also accepts compose's `!reset` and `!override` tags."""


def _construct_untagged(loader, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


_ComposeLoader.add_constructor('!reset', lambda loader, node: _Reset())
_ComposeLoader.add_constructor('!override', _construct_untagged)


def _composeFile(directory):
    from portmgr.portmgr import compose_names
    for name in compose_names:
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return path
    return None


def _activeProfiles():
    return {p.strip() for p in os.environ.get('COMPOSE_PROFILES', '').split(',') if p.strip()}


def _readCompose(directory='.'):
    """The stack's compose file as a dict, or None if it can't be read."""
    path = _composeFile(directory)
    if path is None:
        return None
    try:
        with open(path) as stream:
            data = yaml.load(stream, Loader=_ComposeLoader)
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get('services') or {}, dict):
        return None
    return data


def _buildEntry(service):
    """The build keys of one compose service, or None if it has no `build:`."""
    if not isinstance(service, dict):
        return None
    build = service.get('build')
    if build is None or isinstance(build, _Reset):
        return None
    return {key: service[key] for key in (*BUILD_KEYS, TIMEOUT_KEY)
            if key in service and not isinstance(service[key], _Reset)}


def _buildServices(data):
    active = _activeProfiles()
    services = {}
    for name, service in (data.get('services') or {}).items():
        entry = _buildEntry(service)
        if entry is None:
            continue
        profiles = service.get('profiles') or []
        if profiles and '*' not in active and not active.intersection(profiles):
            continue
        services[name] = entry
    return services


def _serviceContexts(entry):
    """Names of the services an entry's `build.additional_contexts` uses as `service:<name>`."""
    build = entry.get('build')
    contexts = build.get('additional_contexts') if isinstance(build, dict) else None
    if isinstance(contexts, dict):
        values = contexts.values()
    elif isinstance(contexts, list):
        values = [item.partition('=')[2] for item in contexts if isinstance(item, str)]
    else:
        values = []
    return [v[len('service:'):] for v in values
            if isinstance(v, str) and v.startswith('service:')]


def _contextDependencies(services, data):
    """Build entries of the services that `services` name as `service:` contexts,
    transitively, whatever their profiles: compose needs them in the same file."""
    defined = data.get('services') or {}
    deps = {}
    pending = [n for entry in services.values() for n in _serviceContexts(entry)]
    while pending:
        name = pending.pop(0)
        if name in services or name in deps:
            continue
        entry = _buildEntry(defined.get(name))
        if entry is None:
            continue  # unknown or image-only: let compose report it
        deps[name] = entry
        pending.extend(_serviceContexts(entry))
    return deps


def getBuildServices(directory='.'):
    """{service: {build, image, platform}} for every service with its own `build:`,
    read from the compose file without docker compose, or None if it can't be read.
    Profiled services count only if COMPOSE_PROFILES names one of their profiles."""
    data = _readCompose(directory)
    if data is None:
        return None
    return _buildServices(data)


def _buildSecrets(services, data):
    """The top-level `secrets:` entries that the services' `build.secrets` name."""
    defined = data.get('secrets') or {}
    if not isinstance(defined, dict):
        return {}
    names = []
    for service in services.values():
        build = service.get('build')
        refs = build.get('secrets') if isinstance(build, dict) else None
        for ref in refs if isinstance(refs, list) else []:
            name = ref.get('source') if isinstance(ref, dict) else ref
            if name in defined and name not in names:
                names.append(name)
    return {name: defined[name] for name in names}


def writeBuildFile(services, name=None, directory='.', secrets=None):
    """Write BUILD_FILE with only `services`, the project `name` and the
    top-level `secrets` their builds use; return its path."""
    content = {'name': name} if name else {}
    content['services'] = {svc: {k: v for k, v in values.items() if not k.startswith('x-')}
                           for svc, values in services.items()}
    if secrets:
        content['secrets'] = secrets
    path = os.path.join(directory, BUILD_FILE)
    with open(path, 'w') as stream:
        yaml.safe_dump(content, stream, sort_keys=False)
    return path


@contextmanager
def buildFile(directory='.'):
    """Yield (buildable services, compose file arguments) for `r` and `b`.

    Normally the services come from the compose file itself and are written to
    BUILD_FILE (removed afterwards), so compose never sees the rest of the stack.
    If the compose file can't be read, fall back to `docker compose config`."""
    data = _readCompose(directory)
    if data is None:
        print('Note: could not read the compose file, falling back to docker compose config')
        yield getServices(includeOnlyBuildable=True), []
        return
    services = _buildServices(data)
    # `service:` context bases go into the file but aren't built or pushed on their own
    written = {**services, **_contextDependencies(services, data)}
    path = writeBuildFile(written, data.get('name'), directory,
                          _buildSecrets(written, data))
    try:
        yield services, ['-f', BUILD_FILE]
    finally:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def getServices(includeOnlyBuildable=False):
    flush_output()
    data = check_output(['docker', 'compose', 'config', '--format', 'json'])
    config = json.loads(data)
    services = config['services']
    if includeOnlyBuildable:
        services = {name: values for name, values in services.items() if 'build' in values.keys()}
    return services


def getServicesRunning():
    flush_output()
    data = check_output(['docker', 'compose', 'ps', '--format', 'json'])
    try:
        lines = data.decode().splitlines()
        if len(lines) > 1:
            container_list = []
            for line in lines:
                #print(f'l: {line}')
                container_list.append(json.loads(line.strip()))
        else:
            container_list = json.loads(data)
    except Exception as e:
        print(e)
        print(data.decode())
    if isinstance(container_list, dict):
        container_names = [container_list['Name']]
    else:
        container_names = [s['Name'] for s in container_list]
    return container_names


def getImages():
    flush_output()
    data = check_output(['docker', 'compose', 'images', '--format', 'json'])
    image_list = json.loads(data)
    images = [
        {'ID': image['ID'],
         'Name': image['Repository'],
         'ContainerName': image['ContainerName'],
         'Tag': image['Tag']}
        for image in image_list
    ]
    return images


def getStats():
    containers = getServicesRunning()
    flush_output()
    data = check_output(['docker', 'stats', '--format', 'json', '--no-stream'] + containers, text=True).strip()
    data_lines = data.split('\n')
    stats = [json.loads(line) for line in data_lines]
    return stats


def pushRegistry():
    """(registry, push address) from PORTMGR_PUSH_REGISTRY=<registry>=<push address>,
    None when it is unset; ValueError when it is anything else."""
    value = os.environ.get(PUSH_REGISTRY_ENV, '').strip()
    if not value:
        return None
    registry, _, address = value.partition('=')
    registry, address = registry.strip().rstrip('/'), address.strip().rstrip('/')
    if not registry or not address:
        raise ValueError(f'{PUSH_REGISTRY_ENV}={value!r} is not <registry>=<push address>')
    return registry, address


def pushRef(ref, push_registry):
    """`ref` under the push address if it is in the registry, else unchanged."""
    registry, address = push_registry
    return address + ref[len(registry):] if ref.startswith(registry + '/') else ref


def getImageRefs(files):
    """{service: [image and build.tags]} with variables expanded, as compose reads them."""
    flush_output()
    data = check_output(['docker', 'compose', *files, 'config', '--format', 'json'])
    refs = {}
    for name, service in json.loads(data)['services'].items():
        build = service.get('build') or {}
        found = [service.get('image'), *(build.get('tags') or [])]
        refs[name] = list(dict.fromkeys(ref for ref in found if ref))
    return refs


def runDocker(args, **kwargs):
    flush_output()
    return run(['docker', *args], **kwargs).returncode


def runCompose(args, **kwargs):
    command = ['docker', 'compose']
    if os.environ.get("PORTMGR_IN_SCRIPT", "").lower() == "true":
        command += ["--ansi", "never"]
    command += list(args)
    flush_output()
    return run(command, **kwargs).returncode

def runBuildx(args, **kwargs):
    command = ['docker', 'buildx']
    command += list(args)
    flush_output()
    return run(command, **kwargs).returncode
