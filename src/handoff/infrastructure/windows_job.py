"""Place the verifier and all normal child processes in a kill-on-close Windows job."""

import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import pywintypes
    import win32api
    import win32job

    @contextmanager
    def start_job(
        args: list[str], cwd: Path, env: dict[str, str]
    ) -> Iterator[tuple[subprocess.Popen[bytes], Callable[[], None]]]:
        name = "Local\\HandOff-" + uuid.uuid4().hex
        job = None
        try:
            job = win32job.CreateJobObject(None, name)
            info = win32job.QueryInformationJobObject(
                job, win32job.JobObjectExtendedLimitInformation
            )
            info["BasicLimitInformation"]["LimitFlags"] |= (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            # Launch trusted installed code in isolated mode. The wrapper joins the job
            # itself before starting the selected interpreter, even with venv redirectors.
            process = subprocess.Popen(
                [sys.executable, "-I", "-B", "-m", __name__, name, *args],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            def terminate() -> None:
                win32job.TerminateJobObject(job, 1)
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                deadline = time.monotonic() + 5
                while win32job.QueryInformationJobObject(
                    job, win32job.JobObjectBasicAccountingInformation
                )["ActiveProcesses"]:
                    if time.monotonic() >= deadline:
                        raise OSError("Windows verifier processes did not terminate")
                    time.sleep(0.01)

            try:
                yield process, terminate
            finally:
                terminate()
        except pywintypes.error as exc:
            raise OSError(f"Could not contain Windows verifier processes: {exc}") from exc
        finally:
            if job is not None:
                job.Close()


if __name__ == "__main__" and sys.platform == "win32":
    membership = win32job.OpenJobObject(win32job.JOB_OBJECT_ASSIGN_PROCESS, False, sys.argv[1])
    try:
        win32job.AssignProcessToJobObject(membership, win32api.GetCurrentProcess())
    finally:
        membership.Close()
    sys.exit(subprocess.call(sys.argv[2:]))
