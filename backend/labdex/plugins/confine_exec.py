"""Launcher for confine.py: lock this process with Landlock, then run the tool in its place.

    python -I confine_exec.py '{"read": [...], "write": [...], "files_rw": [...]}' -- tool args…

Loaded as a file (python -I), so it imports nothing from the folder it is in except landlock.py,
by path. Landlock stays on across exec, for the tool and everything it starts.
"""
import importlib.util
import json
import os
import sys


def main() -> None:
    if len(sys.argv) < 4 or sys.argv[2] != "--":
        sys.stderr.write("usage: confine_exec.py SPEC -- COMMAND…\n")
        sys.exit(2)
    spec = json.loads(sys.argv[1])
    cmd = sys.argv[3:]
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "landlock.py")
    s = importlib.util.spec_from_file_location("labdex_landlock", path)
    landlock = importlib.util.module_from_spec(s)
    s.loader.exec_module(landlock)
    try:
        landlock.restrict(spec["read"], spec["write"], spec.get("files_rw", []))
    except OSError as e:
        sys.stderr.write(f"labdex: can't confine {cmd[0]}: {e}\n")
        sys.exit(126)
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    main()
