"""Runs inside the sandbox container: reads a job as JSON on stdin, prints the result as JSON on stdout.

Nothing printed here is trusted by the bot, since the code being run could tamper with it.
"""

import base64
import json
import os
import shutil
import signal
import subprocess
import sys

WORK, PACKAGES = os.environ.get("SANDBOX_WORK", "/work"), os.environ.get("SANDBOX_PACKAGES", "/packages")
MAX_OUTPUT = 12_000  # characters
MAX_FILE, MAX_FILES_TOTAL, MAX_FILES = 8 * 2 ** 20, 20 * 2 ** 20, 10


def run(job: dict) -> dict:
    script, log = os.path.join(WORK, "main.py"), os.path.join(WORK, ".output")
    with open(script, "w", encoding="utf-8") as file:
        file.write(job["code"])
    env = {"PATH": os.environ.get("PATH", ""), "HOME": WORK, "PYTHONPATH": PACKAGES, "PYTHONUNBUFFERED": "1",
           "PYTHONDONTWRITEBYTECODE": "1", "MPLBACKEND": "Agg", "MPLCONFIGDIR": "/tmp", "LANG": "C.UTF-8"}
    timed_out = False
    with open(log, "wb") as output:
        process = subprocess.Popen([sys.executable, script], cwd=WORK, env=env, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            process.wait(job["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)  # also whatever it left running
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
    return {"output": shortened(log), "exit_code": process.returncode, "timed_out": timed_out, "files": collect()}


def shortened(path: str) -> str:
    """The start and the end of the output: the end has the error message."""
    half = MAX_OUTPUT // 2
    with open(path, "rb") as file:
        size = os.path.getsize(path)
        if size <= MAX_OUTPUT:
            return file.read().decode("utf-8", "replace")
        start = file.read(half)
        file.seek(-half, os.SEEK_END)
        return start.decode("utf-8", "replace") + "\n[...]\n" + file.read().decode("utf-8", "replace")


def collect() -> list[dict]:
    files, total = [], 0
    for entry in sorted(os.scandir(WORK), key=lambda entry: entry.name):
        if entry.name == "main.py" or entry.name.startswith(".") or not entry.is_file(follow_symlinks=False):
            continue
        size = entry.stat(follow_symlinks=False).st_size
        if size > MAX_FILE or total + size > MAX_FILES_TOTAL or len(files) >= MAX_FILES:
            continue
        total += size
        with open(entry.path, "rb") as file:
            files.append({"name": entry.name, "data": base64.b64encode(file.read()).decode("ascii")})
    return files


def install(job: dict) -> dict:
    # --only-binary: wheels are just unpacked, while building a source package would run its code, and this
    # container (unlike the one that runs code) is online
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pip", "install", "--only-binary", ":all:", "--no-cache-dir", "--no-input",
         "--no-compile", "--disable-pip-version-check", "--quiet", "--upgrade", "--target", PACKAGES, "--",
         *job["packages"]],
        capture_output=True, text=True, timeout=job["timeout"], stdin=subprocess.DEVNULL)
    if result.returncode != 0:
        return {"error": result.stderr[-1500:]}
    size = sum(os.lstat(os.path.join(folder, name)).st_size for folder, _, names in os.walk(PACKAGES) for name in names)
    if size > job["max_mb"] * 2 ** 20:
        for entry in os.scandir(PACKAGES):
            shutil.rmtree(entry.path) if entry.is_dir(follow_symlinks=False) else os.unlink(entry.path)
        return {"error": f"installed packages went over {job['max_mb']} MB, so all of them were removed. "
                         f"Install just what you need."}
    return {"installed": sorted({entry.name.split("-")[0] for entry in os.scandir(PACKAGES)
                                 if entry.name.endswith(".dist-info")})}


if __name__ == "__main__":
    job = json.loads(sys.stdin.read())
    try:
        answer = {"run": run, "install": install}[job["mode"]](job)
    except Exception as e:
        answer = {"error": f"{type(e).__name__}: {e}"}
    print(json.dumps(answer))
