"""PORTMGR_JOBS: the real CLI in a subprocess with a fake `docker` on PATH that
sleeps and logs when it starts and ends."""
import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from portmgr import command_list, parallel

STACKS = ("one", "two", "three", "four", "five")

FAKE_DOCKER = textwrap.dedent("""\
    #!/bin/sh
    # Logs "start|end <stack> <args>" to $FAKE_LOG. Fails always in $FAKE_FAIL,
    # only the first time in $FAKE_FAIL_ONCE, with exit code ${FAKE_RC:-1}.
    stack=$(basename "$PWD")
    if [ -e fake-config.json ]; then
        case "$*" in *" config "*) exec cat fake-config.json ;; image*)
            echo '["PG_MAJOR=18", "PGDATA=/var/lib/postgresql/18/docker"]'; exit 0 ;; esac
    fi
    echo "start $stack $*" >> "$FAKE_LOG"
    [ -n "$FAKE_PIDS" ] && echo $$ >> "$FAKE_PIDS"
    echo "out-1 $stack"
    [ "$stack" = "$FAKE_TOUCH_IN" ] && touch "$FAKE_TOUCH"
    case " $FAKE_SLOW " in *" $stack "*) sleep 0.6 ;; esac
    if [ -n "$FAKE_HANG" ]; then exec sleep 30; fi
    sleep "${FAKE_SLEEP:-0.2}"
    echo "err-2 $stack" >&2
    printf "out-3 $stack"
    echo "end $stack $*" >> "$FAKE_LOG"
    case " $FAKE_FAIL " in *" $stack "*) exit "${FAKE_RC:-1}" ;; esac
    case " $FAKE_FAIL_ONCE " in *" $stack "*)
        [ -e "$FAKE_LOG.$stack" ] || { touch "$FAKE_LOG.$stack"; exit 1; } ;;
    esac
    exit 0
""")


class Tree:
    def __init__(self, tmp_path):
        self.path = tmp_path
        self.root = tmp_path / "tree"
        self.events_file = tmp_path / "events"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        docker = bin_dir / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        for name in STACKS:
            (self.root / name).mkdir(parents=True)
            (self.root / name / "docker-compose.yml").write_text(
                "services:\n  app:\n    image: nginx\n")
        (self.root / "dckrsub.yml").write_text("".join(f"- {n}\n" for n in STACKS))
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("PORTMGR_", "FAKE_", "COMPOSE_"))}
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env.get('PATH', '')}"
        self.env["FAKE_SLEEP"] = "0.2"
        self.env["FAKE_LOG"] = str(self.events_file)

    def popen(self, *argv, ignore_sigint=False, **env):
        def signals():  # don't inherit them from whatever started pytest
            signal.signal(signal.SIGINT, signal.SIG_IGN if ignore_sigint else signal.SIG_DFL)
            signal.signal(signal.SIGHUP, signal.SIG_DFL)
        return subprocess.Popen(
            [sys.executable, "-m", "portmgr", *argv], cwd=str(self.root),
            env={**self.env, **env}, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
            preexec_fn=signals)

    def run(self, *argv, **env):
        if env.get("PORTMGR_JOBS", "") in ("", "1"):
            env.setdefault("FAKE_SLEEP", "0.02")
        proc = self.popen(*argv, **env)
        out, _ = proc.communicate(timeout=60)
        return proc.returncode, out

    def events(self):
        return [line.split(" ", 2) for line in self.events_file.read_text().splitlines()]

    def started(self):
        return [stack for kind, stack, _ in self.events() if kind == "start"]

    def most_at_once(self):
        now = most = 0
        for kind, _, _ in self.events():
            now += 1 if kind == "start" else -1
            most = max(most, now)
        return most


@pytest.fixture
def tree(tmp_path):
    return Tree(tmp_path)


def block(stack):
    return f"-> {stack}\nout-1 {stack}\nerr-2 {stack}\nout-3 {stack}\n"


def test_at_most_n_at_once_with_unmixed_output(tree):
    rc, out = tree.run("p", PORTMGR_JOBS="3")
    assert rc == 0
    assert tree.most_at_once() == 3
    assert set(tree.started()[:3]) == set(STACKS[:3])
    for stack in STACKS:
        assert block(stack) in out
    assert "running:" not in out  # stdout is no terminal
    assert "Failed" not in out


@pytest.mark.parametrize("env", [{}, {"PORTMGR_JOBS": ""}, {"PORTMGR_JOBS": "1"}])
def test_one_at_a_time_without_it(tree, env):
    _, out = tree.run("p", **env)
    assert tree.most_at_once() == 1
    assert tree.started() == list(STACKS)
    assert "Warning" not in out


@pytest.mark.parametrize("value", ["0", "-2", "four", "2.5", "²"])
def test_invalid_value_warns_and_runs_one_at_a_time(tree, value):
    rc, out = tree.run("p", PORTMGR_JOBS=value)
    assert rc == 0
    assert out.count("Warning: PORTMGR_JOBS=") == 1
    assert tree.most_at_once() == 1


def test_stop_starts_in_reverse_order(tree):
    tree.run("s", PORTMGR_JOBS="2")
    started = tree.started()
    assert set(started[:2]) == {"five", "four"}
    assert started[-1] == "one"


def test_only_these_commands_opt_in(tree):
    from portmgr import portmgr
    for file in os.listdir(os.path.join(portmgr.src_path, "commands")):
        if file.endswith(".py") and file != "__init__.py":
            __import__("portmgr.commands." + file[:-3])
    assert {c for c, v in command_list.items() if v.get("parallel")} == set("pusct")
    tree.run("d", PORTMGR_JOBS="4")
    assert tree.most_at_once() == 1


def test_letters_stay_sequential(tree):
    tree.run("pu", PORTMGR_JOBS="5")
    events = tree.events()
    last_pull = max(i for i, e in enumerate(events) if e[2] == "compose pull")
    first_up = min(i for i, e in enumerate(events) if e[2] == "compose up -d")
    assert last_pull < first_up


@pytest.mark.parametrize("jobs", ["1", "3"])
@pytest.mark.parametrize("command", list("psct"))
def test_failures_reach_the_summary_in_command_order(tree, command, jobs):
    _, out = tree.run(command, PORTMGR_JOBS=jobs, FAKE_FAIL="one four", FAKE_SLOW="one four")
    order = ("four", "one") if command == "s" else ("one", "four")
    assert "Failed containers:\n- %s\n- %s\n" % order in out
    assert "Trying again" not in out


def test_up_retries_once_one_at_a_time_in_order(tree):
    results = tree.path / "results.jsonl"
    _, out = tree.run("u", PORTMGR_JOBS="5", PORTMGR_RESULTS=str(results),
                      FAKE_FAIL_ONCE="two four", FAKE_FAIL="three", FAKE_SLOW="two")
    assert "Trying again, one at a time: two, three, four\n" in out
    assert "Failed containers:\n- three\n\n" in out
    events = tree.events()
    assert [e[:2] for e in events[10:]] == [
        [kind, s] for s in ("two", "three", "four") for kind in ("start", "end")]
    # one line per stack, with the result of the last try; each counted once
    rows = {r["stack"]: r["status"] for r in map(json.loads, results.read_text().splitlines())}
    assert len(results.read_text().splitlines()) == 5
    assert rows == {s: "failed" if s == "three" else "ok" for s in STACKS}
    assert "5/5 services not yet sealed" in out


@pytest.mark.parametrize("jobs", ["1", "4"])
def test_up_footer_counts(tree, jobs):
    (tree.root / "two" / ".migrated").write_text("")
    _, out = tree.run("u", PORTMGR_JOBS=jobs)
    assert out.count("4/5 services not yet sealed") == 1


@pytest.mark.parametrize("jobs", ["1", "4"])
def test_database_block_is_reported_and_not_retried(tree, jobs):
    # postgres:18 on data that still holds a version 14 cluster
    stack = tree.root / "two"
    (stack / "docker-compose.yml").write_text("services:\n  db:\n    image: postgres:18\n")
    (stack / "db" / "global").mkdir(parents=True)
    (stack / "db" / "PG_VERSION").write_text("14\n")
    (stack / "fake-config.json").write_text(json.dumps({"services": {"db": {
        "image": "postgres:18", "volumes": [
            {"type": "bind", "source": str(stack / "db"), "target": "/var/lib/postgresql"}]}}}))
    _, out = tree.run("u", PORTMGR_JOBS=jobs)
    assert "run portmgr U in two" in out
    assert "Not started, database needs portmgr U: two" in out
    assert "Trying again" not in out
    assert "Failed containers:\n- two\n\n" in out
    assert ["start", "two", "compose up -d"] not in tree.events()


def test_compose_exit_code_3_is_no_database_block(tree):
    _, out = tree.run("u", PORTMGR_JOBS="4", FAKE_FAIL="two", FAKE_RC="3")
    assert "Trying again, one at a time: two\n" in out
    assert "Not started" not in out


def test_logs_and_results(tree):
    results = tree.path / "results.jsonl"
    _, out = tree.run("pu", PORTMGR_JOBS="3", PORTMGR_LOG_DIR=str(tree.path / "logs"),
                      PORTMGR_RESULTS=str(results), FAKE_FAIL_ONCE="four")
    assert "out-1" not in out
    assert "-> four FAILED (" in out and "-> one OK (" in out
    one = (tree.path / "logs" / "one.log").read_text()
    assert one.count("-> one\n") == 2 and one.count("out-3 one") == 2
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    assert sorted((r["command"], r["stack"]) for r in rows) == sorted(
        (c, s) for c in "pu" for s in STACKS)
    assert all(r["log"].endswith(f"/logs/{r['stack']}.log") for r in rows)
    assert all(r["duration_s"] >= 0.1 for r in rows)


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_relative_paths_belong_to_the_start_directory(tree, jobs):
    tree.run("p", PORTMGR_JOBS=jobs, PORTMGR_LOG_DIR="logs", PORTMGR_RESULTS="results.jsonl")
    assert len(os.listdir(tree.root / "logs")) == 5
    assert len((tree.root / "results.jsonl").read_text().splitlines()) == 5


def test_stop_file(tree):
    stop, results = tree.path / "STOP", tree.path / "results.jsonl"
    _, out = tree.run("p", PORTMGR_JOBS="2", PORTMGR_STOP_FILE=str(stop),
                      PORTMGR_RESULTS=str(results), FAKE_TOUCH=str(stop), FAKE_TOUCH_IN="one")
    assert "Skipped (stop file):\n- three\n- four\n- five\n" in out
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    assert sorted(r["status"] for r in rows) == ["ok", "ok", "skipped", "skipped", "skipped"]


def test_stop_file_keeps_a_failed_stack_failed(tree):
    stop, results = tree.path / "STOP", tree.path / "results.jsonl"
    _, out = tree.run("u", PORTMGR_JOBS="5", PORTMGR_STOP_FILE=str(stop), FAKE_FAIL="two",
                      PORTMGR_RESULTS=str(results), FAKE_TOUCH=str(stop), FAKE_TOUCH_IN="one")
    assert "Trying again" not in out
    assert "Failed containers:\n- two\n" in out
    assert len(results.read_text().splitlines()) == 5


@pytest.mark.parametrize("signum, ignore_sigint", [
    (signal.SIGINT, False), (signal.SIGTERM, False), (signal.SIGHUP, False),
    (signal.SIGTERM, True),  # started with `&` in a shell script
])
def test_a_signal_to_portmgr_stops_every_child(tree, signum, ignore_sigint):
    pids = tree.path / "pids"
    proc = tree.popen("u", ignore_sigint=ignore_sigint, PORTMGR_JOBS="2", FAKE_HANG="1", FAKE_PIDS=str(pids))
    deadline = time.time() + 20
    while time.time() < deadline and not (
            pids.exists() and len(pids.read_text().splitlines()) == 2):
        time.sleep(0.05)
    os.kill(proc.pid, signum)
    began = time.time()
    out, _ = proc.communicate(timeout=20)
    assert time.time() - began < 10
    assert proc.returncode == 128 + signum
    assert "Interrupted, not started: three, four, five" in out
    assert "Trying again" not in out
    assert len(tree.started()) == 2
    for pid in map(int, pids.read_text().split()):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_status_line_on_a_terminal(tree):
    import pty
    main, sub = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-m", "portmgr", "p"], cwd=str(tree.root),
                            env={**tree.env, "PORTMGR_JOBS": "2", "TERM": "xterm"},
                            stdin=sub, stdout=sub, stderr=sub)
    os.close(sub)
    out = b""
    try:
        while chunk := os.read(main, 4096):
            out += chunk
    except OSError:  # EIO: the other end is closed
        pass
    os.close(main)
    assert proc.wait(timeout=20) == 0
    assert b"[0/5] running: one, two\r\x1b[K" in out
    assert out.rstrip().endswith(b"out-3 five") or b"\r\x1b[K-> five" in out


@pytest.mark.parametrize("value, jobs", [(None, 1), ("", 1), (" 4 ", 4), ("x", 1)])
def test_parse_jobs(value, jobs):
    assert parallel.parse_jobs(value) == jobs
