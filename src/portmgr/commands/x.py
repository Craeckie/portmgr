import os

from portmgr import command_list, command_extra
from portmgr import sealing, secrets

# .age files handled in this run: nested or overlapping targets reach some twice.
_done = set()


def func(action):
    other = [arg for arg in command_extra if arg != '--force']
    if other:
        print(f"  {action['relative']}: D takes only --force, not {other[0]!r}")
        return 1

    pyrage = secrets._load_pyrage()
    if pyrage is None:
        return 1

    force = '--force' in command_extra
    directory = action['directory']
    relative = action['relative']

    # Also catches dotfiles (.env.age) and files in subdirectories (config/*.age).
    age_files = sealing.find_age_files([directory])
    if not age_files:
        return 0

    for age_path in age_files:
        key = os.path.realpath(age_path)
        if key in _done:
            continue
        _done.add(key)
        target = age_path[:-4]
        if os.path.exists(target) and not force:
            continue
        try:
            result = secrets.unseal(age_path, force=force)
            if result != "skipped":
                print(f"  {relative}: decrypted {os.path.relpath(age_path, directory)}")
        except sealing.NotForThisHost:
            print(f"  {relative}: {os.path.relpath(age_path, directory)} is not sealed for this host, skipped")
        except RuntimeError as exc:
            print(f"  {relative}: {exc}")
            return 1
        except Exception as exc:
            print(f"  {relative}: failed to decrypt {os.path.relpath(age_path, directory)}: {exc}")
            return 1

    return 0


command_list['D'] = {
    'hlp': 'Decrypt/unseal sealed secret files (age)',
    'ord': 'nrm',
    'fnc': func,
    'standalone': True,
    'plain_dirs': True,
    'args': ('--force',),
}
