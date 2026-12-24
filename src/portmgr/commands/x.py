import os

from portmgr import command_list, command_extra
from portmgr import sealing, secrets

# .age files handled in this run: nested or overlapping targets reach some twice.
_done = set()


def _name_untracked(directory, relative, tracked, force):
    """Say which sealed files beside the compose file are left out as untracked."""
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if not name.endswith(".age") or path in tracked or not os.path.isfile(path):
            continue
        if force or not os.path.exists(path[:-4]):
            print(f"  {relative}: {name} is not tracked by git, skipped (git add it, or use portseal d)")


def func(action):
    other = [arg for arg in command_extra if arg != '--force']
    if other:
        print(f"  {action['relative']}: D takes only --force, not {other[0]!r}")
        return 1

    pyrage = secrets._load_pyrage()
    if pyrage is None:
        return 1

    force = '--force' in command_extra
    directory = os.path.normpath(action['directory'])
    relative = action['relative']

    # Also catches dotfiles (.env.age) and files in subdirectories (config/*.age).
    try:
        age_files, from_git = secrets.stack_age_files(directory)
    except RuntimeError as exc:
        print(f"  {relative}: {exc}")
        return 1
    if from_git:
        _name_untracked(directory, relative, set(age_files), force)

    for age_path in age_files:
        key = os.path.realpath(age_path)
        if key in _done:
            continue
        _done.add(key)
        target = age_path[:-4]
        if os.path.exists(target) and not force:
            continue
        # Without git, a file further down may be the stack's data: never prompt for it.
        ask = from_git or os.path.dirname(age_path) == directory
        try:
            result = secrets.unseal(age_path, force=force, ask=ask)
            if result != "skipped":
                print(f"  {relative}: decrypted {os.path.relpath(age_path, directory)}")
        except sealing.NotForThisHost:
            print(f"  {relative}: {os.path.relpath(age_path, directory)} is not sealed for this host, skipped")
        except sealing.NeedsPassphrase:
            _done.discard(key)  # its own directory may be a target later
            print(f"  {relative}: {os.path.relpath(age_path, directory)} is sealed with a "
                  "passphrase not known yet, skipped (use portseal d)")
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
