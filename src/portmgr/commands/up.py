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
    _db_skipped.append(relative)
    return False


def func(action):
    directory = action['directory']
    relative = action['relative']

    if not _db_guard(directory, relative):
        return 3

    try:
        res = runCompose(["up", "-d"])
    except Exception as exc:
        print("Error creating " + relative + ": " + str(exc))
        res = 1

    if res != 0:
        print("Error creating " + relative + "!")

    try:
        _total_count[0] += 1
        state, _ = secrets.service_status(directory)
        # CLEAN counts as unsealed on purpose: the secret-key regex has false
        # negatives, so "nothing detected" isn't the same guarantee as ".migrated".
        if state != 'DONE':
            _unsealed_count[0] += 1
    except Exception:
        pass

    return 0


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
    'fin': fin
}
