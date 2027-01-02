"""The code sandbox: runs Python that the model (so: anyone on Discord) wrote, in a throwaway container.

Code runs without network, without privileges, on a read-only filesystem, with limits on memory, CPU,
processes and time. Only installing packages is online, and that never runs anyone's code: it happens in a
separate container that only unpacks prebuilt wheels from PyPI into a volume, which running code can read but not
change. Each server/DM has its own volume.
"""

import asyncio
import base64
import json
import os
import re
import uuid
from collections import defaultdict
from pathlib import Path

import config
from constants import MAIN_LOG, Info, Warn

IMAGE_FOLDER = Path(__file__).resolve().parent / "sandbox_image"
MAX_REPLY_BYTES = 40 * 2 ** 20  # the runner's files are at most 20 MB, a third more as base64
MAX_PACKAGES = 10
# a package name, maybe with extras and versions. Notably not an option (-r, --index-url), URL or path.
PACKAGE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}(\[[A-Za-z0-9,._-]{1,80}\])?((==|>=|<=|~=|!=|<|>)[A-Za-z0-9.*+!]{1,40})?")

_slots = asyncio.Semaphore(config.SANDBOX_MAX_PARALLEL)
_volume_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_image_lock = asyncio.Lock()
_image_ready = False


class SandboxError(Exception):
    """Something is wrong with the sandbox itself (as opposed to the code in it)."""


async def install(packages: list[str], scope_id: int) -> dict:
    """Install packages from PyPI for a server/DM. Returns {"installed": [...]} or {"error": ...}."""
    packages = [package.replace(" ", "") for package in packages]
    if len(packages) > MAX_PACKAGES:
        raise ValueError(f"at most {MAX_PACKAGES} packages at once")
    for package in packages:
        if not PACKAGE.fullmatch(package):
            raise ValueError(f"'{package}' is not a valid PyPI package name")
    job = {"mode": "install", "packages": packages, "max_mb": config.SANDBOX_MAX_PACKAGES_MB,
           "timeout": config.SANDBOX_INSTALL_TIMEOUT_SECONDS}
    # pip unpacks in /tmp, which is memory: that bounds how much one install can write
    return await _container(job, scope_id, online=True, tmp_size="768m", memory="1g")


async def run(code: str, scope_id: int) -> dict:
    """Run Python code. Returns {"output", "exit_code", "timed_out", "files": [(name, bytes)]} or {"error": ...}."""
    job = {"mode": "run", "code": code, "timeout": config.SANDBOX_TIMEOUT_SECONDS}
    result = await _container(job, scope_id, online=False, tmp_size="64m", memory=config.SANDBOX_MEMORY)
    if "error" in result:
        return {"error": str(result["error"])[:2000]}
    try:
        files = [(_safe_name(file["name"]), base64.b64decode(file["data"])) for file in result["files"]]
        return {"output": str(result["output"]), "exit_code": int(result["exit_code"]),
                "timed_out": bool(result["timed_out"]), "files": files}
    except (KeyError, TypeError, ValueError) as e:
        raise SandboxError(f"the sandbox returned garbage ({e})")


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.\-]", "_", os.path.basename(str(name)))[-80:]


def _command(name: str, scope_id: int, online: bool, tmp_size: str, memory: str) -> list[str]:
    return [
        config.SANDBOX_RUNTIME, "run", "--rm", "--interactive", "--name", name,
        *([] if online else ["--network", "none"]),
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "1000",
        "--pids-limit", "128", "--memory", memory, "--memory-swap", memory, "--cpus", "1",
        "--tmpfs", f"/tmp:rw,nosuid,nodev,size={tmp_size},mode=1777",
        "--tmpfs", "/work:rw,nosuid,nodev,size=64m,mode=1777",
        "--volume", f"doa-packages-{scope_id}:/packages:{'rw' if online else 'ro'}",
        config.SANDBOX_IMAGE, "python", "-I", "/runner.py",
    ]


async def _container(job: dict, scope_id: int, online: bool, tmp_size: str, memory: str) -> dict:
    """Run one job in a fresh container and return the runner's answer."""
    await _ensure_image()
    name = f"doa-sandbox-{uuid.uuid4().hex[:12]}"
    async with _volume_locks[str(scope_id)], _slots:
        process = await _start(_command(name, scope_id, online, tmp_size, memory))
        try:
            # the runner enforces the real time limit; this one is for when it is stuck or was tampered with
            async with asyncio.timeout(job["timeout"] + 20):
                process.stdin.write(json.dumps(job).encode())
                process.stdin.close()
                reply, errors = await asyncio.gather(_read(process.stdout, MAX_REPLY_BYTES),
                                                     _read(process.stderr, 100_000))
                await process.wait()
        except (TimeoutError, OSError, SandboxError) as e:
            raise SandboxError(f"the sandbox had to be stopped ({str(e) or 'it took too long'})")
        finally:
            if process.returncode is None:
                process.kill()
                killer = await _start([config.SANDBOX_RUNTIME, "kill", name])
                await killer.communicate()
    try:
        answer = json.loads(reply)
        if not isinstance(answer, dict):
            raise ValueError
        return answer
    except ValueError:
        MAIN_LOG.log(
            Warn(f"Sandbox failed (exit code {process.returncode}): {errors.decode(errors='replace')[-1000:]}"))
        raise SandboxError("the code used too much memory, or the sandbox isn't working")


async def _read(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Read everything, but give up on a stream that goes over the limit instead of filling our memory."""
    data = bytearray()
    while chunk := await stream.read(65536):
        data += chunk
        if len(data) > limit:
            raise SandboxError("it printed too much")
    return bytes(data)


async def _start(command: list[str]) -> asyncio.subprocess.Process:
    # the bot's secrets are in its environment: nothing that has to do with the sandbox gets to see them
    env = {key: value for key, value in os.environ.items() if not key.startswith("DOA_")}
    pipe = asyncio.subprocess.PIPE
    try:
        return await asyncio.create_subprocess_exec(*command, stdin=pipe, stdout=pipe, stderr=pipe, env=env)
    except FileNotFoundError:
        raise SandboxError(f"{config.SANDBOX_RUNTIME} is not installed on the bot's computer")


async def _ensure_image() -> None:
    """Build the sandbox image if it doesn't exist yet (takes a minute or two, once)."""
    global _image_ready
    async with _image_lock:
        if _image_ready:
            return
        check = await _start([config.SANDBOX_RUNTIME, "image", "inspect", config.SANDBOX_IMAGE])
        await check.communicate()
        if check.returncode != 0:
            MAIN_LOG.log(Info("Building the sandbox image..."))
            build = await _start([config.SANDBOX_RUNTIME, "build", "--tag", config.SANDBOX_IMAGE,
                                  "--file", str(IMAGE_FOLDER / "Containerfile"), str(IMAGE_FOLDER)])
            _, errors = await build.communicate()
            if build.returncode != 0:
                MAIN_LOG.log(Warn(f"Could not build the sandbox image: {errors.decode(errors='replace')[-1500:]}"))
                raise SandboxError("the sandbox isn't set up or isn't running on the bot's computer")
            MAIN_LOG.log(Info("Sandbox image is ready."))
        _image_ready = True
