"""Run a program outside the sandbox, with a limit on its time and its output."""
import os
import signal
import subprocess as sp
import threading

from . import Failure

SHOWN = 20_000  # characters of output that an agent gets to see


def kill(process, number=signal.SIGKILL):
    try:
        os.killpg(process.pid, number)
    except ProcessLookupError:
        pass


class Host:
    """The programs of one run. After stop() the current one ends and no new one starts."""

    def __init__(self):
        self.process, self.stopped = None, False

    def stop(self):
        self.stopped = True
        if self.process:
            kill(self.process)

    def run(self, command, data=None, env=None, cwd=None, seconds=900, limit=1_000_000):
        """Return the exit code, the output and the errors. More output than the limit is a failure."""
        if self.stopped:
            raise Failure("the run is over")
        name = command[0]
        try:
            process = sp.Popen(command, stdin=sp.DEVNULL if data is None else sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE,
                               env=env, cwd=cwd, start_new_session=True)
        except OSError as error:
            raise Failure(f"{name}: {error.strerror}") from None
        self.process = process
        output, errors, over = bytearray(), bytearray(), []

        def read():
            while part := process.stdout.read1(65536):
                if len(output) + len(part) > limit:
                    over.append(True)
                    kill(process)
                    return
                output.extend(part)

        def complain():
            while part := process.stderr.read1(65536):
                errors.extend(part)
                del errors[:-SHOWN]

        def feed():
            try:
                process.stdin.write(data)
                process.stdin.close()
            except OSError:
                pass
        threads = [threading.Thread(target=task, daemon=True)
                   for task in (read, complain, *([feed] if data is not None else []))]
        for thread in threads:
            thread.start()
        try:
            process.wait(seconds)
        except sp.TimeoutExpired:
            raise Failure(f"{name} took longer than {max(1, round(seconds / 60))} minutes") from None
        finally:
            kill(process)
            process.wait()
            for thread in threads:
                thread.join(5)
            self.process = None
        if over:
            raise Failure(f"{name} wrote more than {limit:,} bytes")
        if self.stopped:
            raise Failure("the run is over")
        return process.returncode, bytes(output), bytes(errors)


def tail(*parts, limit=SHOWN):
    text = "".join(part.decode(errors="replace") if isinstance(part, bytes) else part for part in parts).strip()
    return text if len(text) <= limit else "[...]\n" + text[-limit:]
