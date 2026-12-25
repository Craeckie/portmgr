"""PORTMGR_JOBS: run a command on several stacks at once.

Each stack gets its own forked child, because the working directory, fd 1/2 and
the module globals of a command belong to the whole process. The child's output
goes to a file (its log with PORTMGR_LOG_DIR, else a temp file that the parent
prints as one block), its exit code and the keys the command added to `action`
come back as JSON. Only the parent prints, writes the results file and starts
stacks.
"""
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager

from portmgr.runlog import flush_output

JOBS_ENV = 'PORTMGR_JOBS'
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def parse_jobs(value):
    """The number of stacks to run at once; unset or empty is 1, anything but a
    whole number from 1 up is reported and counts as 1."""
    text = (value or '').strip()
    if not text:
        return 1
    if text.isascii() and text.isdigit() and int(text) >= 1:
        return int(text)
    sys.stderr.write(f'Warning: {JOBS_ENV}={value!r} is not a whole number from 1 up, '
                     f'running one stack at a time\n')
    return 1


class _Job:
    def __init__(self, action, start, log, output, state):
        self.action = action
        self.start = start
        self.log = log          # path of the stack's log, or None
        self.output = output    # what the child writes to
        self.state = state      # the child's JSON answer


class _Status:
    """The 'running: ...' line at the bottom of a terminal."""

    def __init__(self, total):
        self.total = total
        self.shown = False
        self.enabled = (sys.stdout.isatty() and os.environ.get('TERM') != 'dumb'
                        and os.environ.get('PORTMGR_IN_SCRIPT', '').lower() != 'true')

    def clear(self):
        if self.shown:
            sys.stdout.write('\r\033[K')
            sys.stdout.flush()
            self.shown = False

    def show(self, done, names):
        if not self.enabled or not names:
            return
        self.clear()
        text = f'[{done}/{self.total}] running: {", ".join(names)}'
        width = shutil.get_terminal_size().columns - 1
        sys.stdout.write(text if len(text) <= width else text[:max(width - 3, 0)] + '...')
        sys.stdout.flush()
        self.shown = True


class _Stopper:
    """Passes Ctrl-C, SIGTERM and SIGHUP on to every running child. The children
    are in process groups of their own, so that a signal sent only to portmgr
    also reaches their docker processes; the second signal kills them."""

    def __init__(self):
        self.running = {}   # pid -> _Job
        self.signum = None

    def __call__(self, signum, frame):
        if self.signum is not None:
            send = signal.SIGKILL
        else:  # not SIGINT for all: a job started with `&` in a script ignores it
            send = signal.SIGINT if signum == signal.SIGINT else signal.SIGTERM
        self.signum = self.signum or signum
        for pid in list(self.running):
            try:
                os.killpg(pid, send)
            except (ProcessLookupError, PermissionError):
                pass

    @contextmanager
    def installed(self):
        # an ignored SIGHUP (nohup) stays ignored
        old = {s: signal.getsignal(s) for s in STOP_SIGNALS}
        for signum, handler in old.items():
            if handler != signal.SIG_IGN:
                signal.signal(signum, self)
        try:
            yield
        finally:
            if self.running:  # portmgr itself failed, e.g. its stdout was closed
                self(signal.SIGTERM, None)
            for signum, handler in old.items():
                signal.signal(signum, handler)


def _child(job, func, mask):
    """Run the command in the forked child; never returns."""
    rc = 1
    try:
        os.setpgid(0, 0)
        for signum in STOP_SIGNALS:
            if signal.getsignal(signum) != signal.SIG_IGN:
                signal.signal(signum, signal.default_int_handler)  # KeyboardInterrupt
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.close(null)
        os.dup2(job.output.fileno(), 1)
        os.dup2(job.output.fileno(), 2)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        os.chdir(job.action['directory'])
        if job.log:
            print('-> ' + job.action['relative'])
        rc = func(job.action)
        extra = {k: v for k, v in job.action.items() if k not in ('directory', 'relative')}
        with open(job.state.fileno(), 'w', closefd=False) as stream:
            json.dump({'rc': rc, 'action': extra}, stream)
        rc = 0 if rc == 0 else 1
    except KeyboardInterrupt:
        print('Interrupted')
        rc = 130
    except Exception as exc:
        print('Error: ' + str(exc))
        rc = 1
    except BaseException:
        traceback.print_exc()
        rc = 1
    finally:
        flush_output()
        os._exit(rc)


def _start(action, func, recorder, stopper):
    log, output = recorder.open_log(action['relative'])
    if output is None:
        output = tempfile.TemporaryFile()
    job = _Job(action, time.time(), log, output, tempfile.TemporaryFile())
    flush_output()
    # No signal between the fork and the entry in `running`: it would miss the child.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
    try:
        pid = os.fork()
        if pid == 0:
            _child(job, func, mask)
        try:
            os.setpgid(pid, pid)  # the child does the same; whoever is first
        except OSError:
            pass
        stopper.running[pid] = job
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _finish(job, wait_status):
    """The command's exit code; takes over what the child added to the action."""
    try:
        job.state.seek(0)
        answer = json.loads(job.state.read())
        job.action.update(answer['action'])
        return answer['rc']
    except ValueError:  # it died before it could answer
        return os.waitstatus_to_exitcode(wait_status) or 1
    finally:
        job.state.close()


def _print_block(job):
    """The stack's header and its whole output."""
    print('-> ' + job.action['relative'])
    flush_output()
    job.output.seek(0)
    last = b'\n'
    while chunk := job.output.read(65536):
        sys.stdout.buffer.write(chunk)
        last = chunk[-1:]
    if last != b'\n':
        sys.stdout.buffer.write(b'\n')
    sys.stdout.buffer.flush()


def run_parallel(actions, command, func, recorder, jobs, retry=False):
    """Run `func` on every stack, at most `jobs` at once, started in order.
    Yields (action, rc) as each stack is finished with; rc is None if the stop
    file skipped it. With `retry`, failed stacks run once more at the end, one at
    a time and in order, unless the command set action['no_retry'].
    Exits with 128+signal after Ctrl-C, SIGTERM or SIGHUP."""
    pending = list(actions)
    again = {}      # directory -> (job, rc, duration) of a stack to retry
    done = 0
    stopper = _Stopper()
    status = _Status(len(pending))
    with stopper.installed():
        while pending or stopper.running:
            while pending and len(stopper.running) < jobs and stopper.signum is None:
                action = pending.pop(0)
                if recorder.should_skip():
                    status.clear()
                    recorder.skip(action['relative'], command)
                    done += 1
                    yield action, None
                else:
                    action.pop('images', None)
                    action.pop('no_retry', None)
                    _start(action, func, recorder, stopper)
            if not stopper.running:
                break
            status.show(done, [job.action['relative'] for job in stopper.running.values()])
            pid, wait_status = os.wait()
            job = stopper.running.pop(pid, None)
            if job is None:
                continue
            duration = time.time() - job.start
            rc = _finish(job, wait_status)
            done += 1
            status.clear()
            if not job.log:
                _print_block(job)
            job.output.close()
            recorder.print_status(job.action['relative'], rc, duration)
            if retry and rc != 0 and not job.action.get('no_retry'):
                again[job.action['directory']] = job, rc, duration
            else:
                recorder.record_run(job.action, command, rc, job.start, duration, job.log)
                yield job.action, rc

    retries = [again[a['directory']] for a in actions if a['directory'] in again]
    if stopper.signum is None and retries and not recorder.should_skip():
        print('Trying again, one at a time: '
              + ', '.join(job.action['relative'] for job, _, _ in retries))
        while retries and not recorder.should_skip():
            action = retries.pop(0)[0].action
            yield action, recorder.run_in_directory(action, command, func)
    for job, rc, duration in retries:  # stopped before their second try
        recorder.record_run(job.action, command, rc, job.start, duration, job.log)
        yield job.action, rc

    if stopper.signum is not None:
        if pending:
            print('Interrupted, not started: ' + ', '.join(a['relative'] for a in pending))
        else:
            print('Interrupted')
        flush_output()
        sys.exit(128 + stopper.signum)
