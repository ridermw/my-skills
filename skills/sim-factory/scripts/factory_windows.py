"""Start and stop a configured check on Windows.

Windows starts a .cmd or .bat file through cmd.exe, which reads the arguments as shell text. This module
puts them in quotes, and refuses the characters that quotes do not protect.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Callable

from factory_queue import FactoryError

PROGRAMS = (".com", ".exe", ".bat", ".cmd")  # Windows can start only these types directly.
CREATE_SUSPENDED = 0x4
STOP_SECONDS = 30


def find_program(name: str, cwd: Path, search: str) -> str | None:
    """Find the file for a command name. Popen looks for .exe only, and not in `cwd` for a relative path."""
    endings = ("",) if name.lower().endswith(PROGRAMS) else PROGRAMS
    listed = [folder.strip('"') for folder in search.split(os.pathsep)]  # Windows permits quotes in the PATH.
    folders = [str(cwd)] if os.path.dirname(name) else filter(os.path.isabs, listed)
    for folder in folders:
        for ending in endings:
            path = os.path.normpath(os.path.join(folder, name + ending))
            if os.path.isfile(path):
                return path
    return None


def command_line(program: str, arguments: list[str]) -> str:
    if not program.lower().endswith((".bat", ".cmd")):
        return subprocess.list2cmdline([program, *arguments])

    def quote(part: str) -> str:
        if re.fullmatch(r"[\w./\\:@+-]+", part, re.ASCII):
            return part
        if re.search(r'["%!\r\n]|\\$', part):  # Scripts and programs do not agree about \ before a quote.
            raise OSError(f"Windows would change {part!r}, because {os.path.basename(program)} is a script. "
                          'Do not use ", %, !, a line break, or \\ at the end of a part that needs quotes')
        return f'"{part}"'
    return " ".join(map(quote, [program, *arguments]))


def start(command: list[str], cwd: Path, env: dict[str, str],
          **options: Any) -> tuple[subprocess.Popen, Callable[[], None]]:
    """Start a command in a job object. Return the process and a function that stops the whole job.

    Each process that the command starts is also in the job. No other process is in it.
    """
    program = find_program(command[0], cwd, env.get("PATH", ""))
    if program is None:
        raise FileNotFoundError(f"{command[0]} is not a program or a .cmd or .bat script on the PATH")
    line = command_line(program, command[1:])
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    job = wintypes.HANDLE(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    process = None
    try:
        # The process waits until it is in the job. Otherwise, a child could start outside the job.
        process = subprocess.Popen(line, cwd=cwd, env=env, creationflags=CREATE_SUSPENDED, **options)
        handle = wintypes.HANDLE(int(process._handle))
        if not kernel.AssignProcessToJobObject(job, handle):
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.WinDLL("ntdll").NtResumeProcess(handle):
            raise OSError("Windows did not resume the process")
    except BaseException:
        if process:
            process.kill()
            process.wait()
        kernel.CloseHandle(job)
        raise

    def stop() -> None:
        facts = (ctypes.c_uint32 * 12)()  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION. Item 10 is ActiveProcesses.
        limit = time.monotonic() + STOP_SECONDS
        try:
            kernel.TerminateJobObject(job, 1)
            # Windows stops them later. Until then, they can keep a file in the temporary checkout open.
            while not kernel.QueryInformationJobObject(job, 1, facts, ctypes.sizeof(facts), None) or facts[10]:
                if time.monotonic() > limit:
                    raise FactoryError(f"a process that {command[0]} started did not stop")
                time.sleep(0.01)
        finally:
            kernel.CloseHandle(job)
    return process, stop
