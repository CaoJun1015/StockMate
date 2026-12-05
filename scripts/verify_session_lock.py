"""Probe the running packaged instance's mutex from a separate Windows session."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.instance_lock import InstanceBusy, acquire


def probe(holder_session, expected_sid):
    sid_info = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"])
    if b'"' + expected_sid.encode("ascii") + b'"' not in sid_info:
        raise ValueError("Different user SID")
    session = wintypes.DWORD()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
        raise ctypes.WinError()
    if session.value == holder_session:
        raise ValueError("Probe and packaged GUI are in the same Windows session")
    try:
        release = acquire()
    except InstanceBusy:
        return dict(blocked=True, session=session.value)
    release()
    raise AssertionError("Acquired the live instance's mutex")


if __name__ == "__main__":
    try:
        report = probe(int(sys.argv[1]), sys.argv[2])
    except Exception as exc:
        report = dict(blocked=False, error=str(exc))
    target = Path(sys.argv[3])
    staging = target.with_suffix(".tmp")
    staging.write_text(json.dumps(report), encoding="utf-8")
    staging.replace(target)
