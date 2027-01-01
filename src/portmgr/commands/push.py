from portmgr import command_list, command_extra, runCompose, runBuildx
import subprocess
import os

from portmgr.runlog import flush_output, format_duration, service_images
from portmgr.wrapper import (buildFile, build_timeout, getImageRefs, pushRef, pushRegistry,
                             runDocker)


def func(action):
    try:
        push_registry = pushRegistry()
    except ValueError as error:
        print(f"Error: {error}")
        return 2
    with buildFile() as (services, files):
        action['images'] = service_images(services)
        # {service: [(ref, ref to push)]}, only for the services with a ref to redirect
        redirects = {}
        if push_registry and services:
            try:
                image_refs = getImageRefs(files)
            except subprocess.CalledProcessError:
                print(f"Error reading the image names of {action['relative']}!")
                return 2
            for service, refs in image_refs.items():
                pairs = [(ref, pushRef(ref, push_registry)) for ref in refs]
                if any(ref != target for ref, target in pairs):
                    redirects[service] = pairs
        return build_and_push(action['relative'], services, files, redirects,
                              no_cache='--no-cache' in command_extra)


def push_redirected(pairs):
    """Push each ref under its push name through an extra tag; 0 if all went through."""
    res = 0
    for ref, target in pairs:
        if ref == target:
            code = runDocker(['push', ref])
        elif (code := runDocker(['tag', ref, target])) == 0:
            try:
                code = runDocker(['push', target])
            finally:
                runDocker(['rmi', target])
        res = res or code
    return res


def build_and_push(relative, services, files, redirects, no_cache=False):
    print('Services to build: ' + ', '.join(services))
    # --pull refreshes FROM, but a cached `RUN apk add` / `apt-get install` layer survives until
    # the base digest changes; --no-cache rebuilds every layer to pick up distro-package fixes.
    cache_flag = ['--no-cache'] if no_cache else []

    res = 0
    for service in services.keys():
        print(f"\nBuilding {service}")
        timeout = build_timeout(service, services[service])
        timed_out = f"Error building {service}! Build timed out after {format_duration(timeout)}."
        pairs = redirects.get(service)

        new_res = 2
        if multi_platform := os.environ.get("PORTMGR_MULTI_PLATFORM", "").lower():
            tag_flags = [flag for _, target in pairs or []
                         for flag in ('--set', f'{service}.tags={target}')]
            try:
                new_res = runBuildx(
                    ['bake',
                     *files,
                     '--pull',
                     *cache_flag,
                     '--push',
                     '--set', f'*.platform={multi_platform}',
                     *tag_flags,
                     service
                     ], timeout=timeout
                )
                if new_res != 0:
                    print(f"Error building {service}!")
            except subprocess.TimeoutExpired:
                print(timed_out)
        else:
            try:
                new_res = runCompose(
                        [*files,
                         'build',
                         '--pull',
                         *cache_flag,
                         '--force-rm',
                         '--compress',
                         service
                         ], timeout=timeout
                        )
                if new_res != 0:
                    print(f"Error building {service}!")
                else:
                    if pairs:
                        new_res = push_redirected(pairs)
                    else:
                        new_res = runCompose(
                                [*files,
                                 'push',
                                 '--ignore-missing',
                                 service
                                 ]
                                )
                    if new_res != 0:
                        print(f"Error pushing {service}!")
            except subprocess.TimeoutExpired:
                print(timed_out)
        if new_res != 0:
            res = new_res
        if os.environ.get("PORTMGR_CLEAN_AFTER_PUSH", "").lower() == "true":
            flush_output()
            subprocess.call(['docker', 'system', 'prune', '--all', '--force'])
            subprocess.call(['docker', 'buildx', 'prune', '--all', '--force'])

    if res != 0:
        print("Error building&pushing " + relative + "!")

    return res


command_list['r'] = {
    'hlp': 'build, push to registry & remove image',
    'ord': 'nrm',
    'fnc': func,
    'args': ('--no-cache',),
}
