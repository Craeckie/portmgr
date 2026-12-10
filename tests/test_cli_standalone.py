import os
import subprocess
import sys

import pytest

pytest.importorskip("pyrage")


def run_portmgr(args, cwd, passphrase="correct horse battery staple"):
    # Inherit PATH/PYTHONPATH etc. so the installed package is importable.
    full_env = dict(os.environ)
    full_env["PORTMGR_PASSPHRASE"] = passphrase
    return subprocess.run(
        [sys.executable, "-m", "portmgr", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=full_env,
    )


def test_seal_unseal_round_trip_without_compose_file(tmp_path):
    # No docker-compose.yml and no dckrsub.yml: traversal finds no stacks, so
    # this only works because E/D are registered as 'standalone' and fall back
    # to the base directory.
    assert not (tmp_path / "docker-compose.yml").exists()
    secret = tmp_path / "app.env"
    original = "DB_PASSWORD=hunter2\n"
    secret.write_text(original)

    sealed = run_portmgr(["E", "app.env"], cwd=tmp_path)
    assert sealed.returncode == 0, sealed.stdout + sealed.stderr
    assert (tmp_path / "app.env.age").is_file()

    secret.unlink()  # drop plaintext so unseal has to recreate it

    unsealed = run_portmgr(["D"], cwd=tmp_path)
    assert unsealed.returncode == 0, unsealed.stdout + unsealed.stderr
    assert secret.read_text() == original


def test_non_standalone_command_skips_compose_less_dir(tmp_path):
    # 'S' (status) is not standalone; in a dir with no stacks it must produce no
    # per-directory output, confirming the fallback is opt-in.
    result = run_portmgr(["S"], cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "->" not in result.stdout


def test_unseal_finds_nested_files(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    (tmp_path / "config").mkdir()
    nested = tmp_path / "config" / "settings.yml"
    nested.write_text("token: abc\n")

    sealed = run_portmgr(["E", "config/settings.yml"], cwd=tmp_path)
    assert sealed.returncode == 0, sealed.stdout + sealed.stderr
    nested.unlink()

    unsealed = run_portmgr(["D"], cwd=tmp_path)
    assert unsealed.returncode == 0, unsealed.stdout + unsealed.stderr
    assert "decrypted config/settings.yml.age" in unsealed.stdout
    assert nested.read_text() == "token: abc\n"


def test_seal_file_named_like_command_letters(tmp_path):
    # 'pass' is made of command letters (pull, attach, stop, stop); as an
    # argument of E it is a file name, never a command.
    (tmp_path / "docker-compose.yml").write_text("services: {}\n")
    (tmp_path / "pass").write_text("hunter2\n")

    result = run_portmgr(["E", "pass"], cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "sealed pass -> pass.age" in result.stdout
    assert "Failed" not in result.stdout
    assert (tmp_path / "pass.age").is_file()


def test_unseal_rejects_other_arguments(tmp_path):
    result = run_portmgr(["D", "x"], cwd=tmp_path)
    assert result.returncode == 2
    assert "D takes only '--force', not 'x'" in result.stderr


def seal_in_place(path, cwd):
    """Seal path with the test passphrase only, as `portseal e` does."""
    env = dict(os.environ)
    env["PORTMGR_PASSPHRASE"] = "correct horse battery staple"
    env["PORTMGR_IDENTITY"] = "/nonexistent"
    result = subprocess.run([sys.executable, "-m", "portmgr.portseal", "e", str(path)],
                            cwd=str(cwd), capture_output=True, text=True, env=env,
                            stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stdout + result.stderr
    path.unlink()


@pytest.fixture
def host_tree(tmp_path):
    # dckrsub-h.yml -> [stack, _includes]; other/ is reached by no chain.
    (tmp_path / "dckrsub-h.yml").write_text("- stack\n- _includes\n")
    files = {
        "stack/docker-compose.yml": "services: {}\n",
        "stack/.env": "A=1\n",
        "stack/config/x": "x\n",
        "_includes/t": "token\n",
        "other/y": "y\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    for name in (".env", "config/x"):
        seal_in_place(tmp_path / "stack" / name, tmp_path)
    seal_in_place(tmp_path / "_includes" / "t", tmp_path)
    seal_in_place(tmp_path / "other" / "y", tmp_path)
    return tmp_path


def run_host(args, cwd):
    env = dict(os.environ)
    env["PORTMGR_PASSPHRASE"] = "correct horse battery staple"
    env["PORTMGR_SUB_NAME"] = "dckrsub-h.yml"
    return subprocess.run([sys.executable, "-m", "portmgr", *args], cwd=str(cwd),
                          capture_output=True, text=True, env=env)


def test_unseal_reaches_plain_leaf_dirs_of_the_chain(host_tree):
    result = run_host(["D"], host_tree)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (host_tree / "stack" / ".env").read_text() == "A=1\n"
    assert (host_tree / "stack" / "config" / "x").read_text() == "x\n"
    assert (host_tree / "_includes" / "t").read_text() == "token\n"
    assert not (host_tree / "other" / "y").exists()
    assert "not sealed for this host" not in result.stdout


def test_compose_commands_ignore_plain_dirs(host_tree):
    # S is a per-stack command: _includes must not show up as a target.
    result = run_host(["S"], host_tree)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "_includes" not in result.stdout
    assert "Failed" not in result.stdout


def test_unseal_file_reached_twice_only_once(host_tree):
    # _includes is reached as a plain dir and again below the base dir listed
    # as a second plain dir: its file must be decrypted once, even with --force.
    (host_tree / "dckrsub-h.yml").write_text("- stack\n- _includes\n- wrap\n")
    (host_tree / "wrap").mkdir()
    (host_tree / "wrap" / "dckrsub.yml").write_text("- ../_includes\n- ../stack/config\n")
    result = run_host(["D", "--force"], host_tree)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("decrypted t.age") == 1, result.stdout
    assert result.stdout.count("x.age") == 1, result.stdout
