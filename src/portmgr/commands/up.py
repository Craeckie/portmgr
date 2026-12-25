from portmgr import command_list, bcolors, runCompose
from portmgr import secrets
from portmgr import dbdocker

_unsealed_count = [0]
_total_count = [0]
_db_skipped = []


def _db_guard(directory, relative):
    """True if the stack may come up; else print why not and remember it."""
    try:
        blocked = dbdocker.guard(directory)
    except Exception as exc:
        blocked = [('?', f'database check failed: {exc}')]
    if not blocked:
        return True
    for service, layout in blocked:
        message = layout if isinstance(layout, str) else layout.message
        print(f"{bcolors.FAIL}Skipped {relative}: {service}: {message}{bcolors.ENDC}")
    if any(not isinstance(lay, str) and lay.kind == 'needs-upgrade' for _, lay in blocked):
        print(f"{bcolors.FAIL}  run portmgr U in {relative}: it moves the data to the new "
              f"major; the old database keeps running until then{bcolors.ENDC}")
    else:
        print(f"  {dbdocker.GUARD_ENV}=off skips this check")
    return False


def func(action):
    directory = action['directory']
    relative = action['relative']

    action.pop('sealed', None)
    action['db_blocked'] = not _db_guard(directory, relative)
    if action['db_blocked']:
        action['no_retry'] = True
        return 3

    try:
        res = runCompose(["up", "-d"])
    except Exception as exc:
        print("Error creating " + relative + ": " + str(exc))
        res = 1

    if res != 0:
        print("Error creating " + relative + "!")

    try:
        state, _ = secrets.service_status(directory)
        # CLEAN counts as unsealed on purpose: the secret-key regex has false
        # negatives, so "nothing detected" isn't the same guarantee as ".migrated".
        action['sealed'] = state == 'DONE'
    except Exception:
        pass

    return res


def done(action):
    """Count one finished stack for the footer. Runs in portmgr's own process;
    with PORTMGR_JOBS, func() ran in a child and only `action` came back."""
    if action.get('db_blocked'):
        _db_skipped.append(action['relative'])
    if 'sealed' in action:
        _total_count[0] += 1
        if not action['sealed']:
            _unsealed_count[0] += 1


def fin():
    if _db_skipped:
        print(f"\n{bcolors.FAIL}Not started, database needs portmgr U: "
              f"{', '.join(_db_skipped)}{bcolors.ENDC}")
    _db_skipped.clear()
    if _unsealed_count[0] > 0:
        print(
            f"\n{bcolors.WARNING}⚠ {_unsealed_count[0]}/{_total_count[0]} "
            f"services not yet sealed{bcolors.ENDC}"
        )
    _unsealed_count[0] = 0
    _total_count[0] = 0


command_list['u'] = {
    'hlp': 'Create container',
    'ord': 'nrm',
    'fnc': func,
    'done': done,
    'fin': fin,
    'parallel': True,
    'retry': True
}
