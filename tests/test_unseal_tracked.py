"""`D` leaves alone what isn't the compose tree's own: sealed files inside a
stack's bind-mounted data, such as another checkout."""
import os
import shutil
import subprocess
import sys

import pytest
import yaml

pyrage = pytest.importorskip("pyrage")

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

PASSPHRASE = "correct horse battery staple"


@pytest.fixture(scope="module")
def identity():
    return pyrage.x25519.Identity.generate()


@pytest.fixture(scope="module")
def key_file(identity, tmp_path_factory):
    path = tmp_path_factory.mktemp("key") / "host.txt"
    path.write_text(f"{identity}\n")
    return str(path)


def sealed_for_host(path, identity, text="A=1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pyrage.encrypt(text.encode(), [identity.to_public()]))


def sealed_with_passphrase(path, passphrase=PASSPHRASE, text="A=1\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pyrage.passphrase.encrypt(text.encode(), passphrase))


def plain(path):
    """The plaintext path of a sealed file."""
    return path.with_suffix("") if path.suffix == ".age" else path


def git(cwd, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "protocol.file.allow=always", *args],
                   cwd=str(cwd), env=env, check=True, capture_output=True)


def run_unseal(cwd, key_file, *args, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PORTMGR_", "GIT_"))}
    env["PORTMGR_IDENTITY"] = key_file
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p)
    env.update(extra)
    # A new session has no controlling terminal, so a passphrase prompt fails
    # the run instead of hanging it.
    return subprocess.run([sys.executable, "-m", "portmgr", "D", *args], cwd=str(cwd), env=env,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          start_new_session=True)


@pytest.fixture
def stack(tmp_path, identity):
    """A compose tree with one stack, a/, whose data holds sealed files too."""
    root = tmp_path / "tree"
    (root / "a").mkdir(parents=True)
    (root / "dckrsub.yml").write_text(yaml.safe_dump(["a"]))
    (root / "a" / "docker-compose.yml").write_text("services: {}\n")
    sealed_for_host(root / "a" / ".env.age", identity)
    data = root / "a" / "data" / "checkout"
    data.mkdir(parents=True)
    sealed_for_host(data / "other.env.age", identity)
    sealed_with_passphrase(data / "test.env.age", "something else")
    return root


def init(root, *tracked):
    git(root, "init", "-q")
    git(root, "add", "dckrsub.yml", "a/docker-compose.yml", *tracked)


def assert_data_untouched(root):
    data = root / "a" / "data" / "checkout"
    assert not (data / "other.env").exists()
    assert not (data / "test.env").exists()


@pytest.mark.parametrize("nested_repo", [False, True])
def test_git_checkout_unseals_tracked_files_only(stack, key_file, nested_repo):
    init(stack, "a/.env.age")
    if nested_repo:
        git(stack / "a" / "data" / "checkout", "init", "-q")
        git(stack / "a" / "data" / "checkout", "add", ".")

    result = run_unseal(stack, key_file)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / ".env").read_text() == "A=1\n"
    assert_data_untouched(stack)
    assert "other.env" not in result.stdout


def test_force_stays_within_tracked_files(stack, key_file):
    init(stack, "a/.env.age")
    (stack / "a" / ".env").write_text("old\n")
    data = stack / "a" / "data" / "checkout"
    (data / "other.env").write_text("mine\n")

    result = run_unseal(stack, key_file, "--force")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / ".env").read_text() == "A=1\n"
    assert (data / "other.env").read_text() == "mine\n"


def test_untracked_file_beside_the_compose_file_is_named(stack, key_file, identity):
    init(stack, "a/.env.age")
    sealed_for_host(stack / "a" / "new.env.age", identity)

    result = run_unseal(stack, key_file)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "a: new.env.age is not tracked by git, skipped" in result.stdout
    assert not (stack / "a" / "new.env").exists()


def test_tracked_files_of_a_submodule_are_unsealed(stack, key_file, identity, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    sealed_for_host(source / "sub.env.age", identity)
    git(source, "init", "-q")
    git(source, "add", ".")
    git(source, "commit", "-qm", "x")
    init(stack, "a/.env.age")
    git(stack, "submodule", "add", "-q", str(source), "a/shared")

    result = run_unseal(stack, key_file)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / "shared" / "sub.env").read_text() == "A=1\n"
    assert_data_untouched(stack)


def test_inherited_git_variables_are_ignored(stack, key_file, tmp_path):
    # As in a git hook of some other repository.
    other = tmp_path / "hooked"
    other.mkdir()
    git(other, "init", "-q")
    init(stack, "a/.env.age")

    result = run_unseal(stack, key_file, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other))

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / ".env").exists()


def test_failing_git_stops_instead_of_walking(stack, key_file):
    # Stands for every other failure, such as "dubious ownership".
    (stack / ".git").write_text("gitdir: /nonexistent\n")

    result = run_unseal(stack, key_file)

    assert "git ls-files failed" in result.stdout, result.stdout + result.stderr
    assert "- a" in result.stdout
    assert not (stack / "a" / ".env").exists()
    assert_data_untouched(stack)


def test_without_a_checkout_nested_repositories_are_not_entered(stack, key_file):
    git(stack / "a" / "data" / "checkout", "init", "-q")

    result = run_unseal(stack, key_file)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / ".env").exists()
    assert_data_untouched(stack)


@pytest.mark.parametrize("env", [{}, {"PORTMGR_PASSPHRASE": PASSPHRASE}])
def test_without_a_checkout_nested_passphrase_files_never_stop_the_run(stack, key_file, env):
    result = run_unseal(stack, key_file, **env)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / ".env").exists()
    assert not (stack / "a" / "data" / "checkout" / "test.env").exists()
    assert "data/checkout/test.env.age is sealed with a" in result.stdout


def test_a_wrong_nested_file_keeps_the_known_passphrase(stack, key_file):
    # The top-level file caches the passphrase; a foreign one in between must
    # not drop it, or the later file of the stack would be skipped.
    sealed_with_passphrase(stack / "a" / "pw.env.age")
    sealed_with_passphrase(stack / "a" / "z" / "late.env.age")

    result = run_unseal(stack, key_file, PORTMGR_PASSPHRASE=PASSPHRASE)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (stack / "a" / "pw.env").exists()
    assert (stack / "a" / "z" / "late.env").exists()


def test_without_git_installed_the_walk_is_used(stack, key_file, tmp_path):
    init(stack, "a/.env.age")
    git(stack / "a" / "data" / "checkout", "init", "-q")
    empty = tmp_path / "bin"
    empty.mkdir()

    result = run_unseal(stack, key_file, PATH=str(empty))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "git not found" in result.stdout
    assert (stack / "a" / ".env").exists()
    assert_data_untouched(stack)
