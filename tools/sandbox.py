"""Running code. sandbox.py is what keeps it contained."""

import config
import sandbox
from tools import ToolContext, tool

if config.ENABLE_SANDBOX:
    @tool(where="both")
    async def run_python(code: str, ctx: ToolContext, packages: list[str] | None = None) -> dict:
        """Write and run a Python program in your sandbox: exact maths, simulations, data crunching, charts, images,
        little experiments. Files the program saves in its current folder are attached to your reply. numpy, pandas,
        matplotlib, pillow and sympy are installed, and you can install more. There is no internet access while code
        runs, no input(), a time limit of 30 seconds, and files don't survive until the next run (packages do).

        Args:
            code: The complete program. Use print() for whatever you want to see.
            packages: PyPI packages to install first, e.g. ["networkx", "qrcode==8.0"]. They stay installed.
        """
        if len(code) > 50_000:
            raise ValueError("the program is too long")
        notes = {}
        if packages:
            installed = await sandbox.install(packages, ctx.scope_id)
            if "error" in installed:
                return {"could_not_install_packages": installed["error"]}
            notes["installed_packages"] = installed.get("installed")
        result = await sandbox.run(code, ctx.scope_id)
        if "error" in result:
            return {**notes, **result}

        attached, skipped = [], []
        for name, data in result.pop("files"):
            allowed = name.rsplit(".", 1)[-1].lower() in config.SANDBOX_FILE_TYPES
            if allowed and not ctx.alone and len(ctx.files) < 10:
                ctx.files.append((name, data))
                attached.append(name)
            else:
                skipped.append(name)
        if attached:
            notes["attached_to_your_reply"] = attached
        if skipped:
            notes["files_not_attached"] = skipped
        return {**notes, **result}
