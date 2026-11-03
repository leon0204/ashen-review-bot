import asyncio
import json
import os
import re
import signal


class ProcessFailure(RuntimeError):
    pass


async def terminate(proc):
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), 12)
    except asyncio.TimeoutError:
        # No SIGKILL: leave an actionable error instead of unsafe force termination.
        raise ProcessFailure("子进程 SIGTERM 后 12 秒仍未退出，需要人工检查")


async def command(argv, *, cwd=None, env=None, timeout=60, stdin=None):
    try:
        proc = await asyncio.create_subprocess_exec(
            *map(str, argv), cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError:
        if cwd is not None and not os.path.isdir(cwd):
            raise ProcessFailure("无法启动子进程：工作目录不存在") from None
        raise ProcessFailure(f"无法启动 {os.path.basename(str(argv[0]))}：程序、链接目标或解释器不存在") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode() if stdin is not None else None), timeout)
    except BaseException:
        await terminate(proc)
        raise
    if proc.returncode:
        # Never include raw stderr: CLIs may echo credentials, environment or PR text.
        reason = f"{os.path.basename(str(argv[0]))} 退出码 {proc.returncode}"
        try:
            error = json.loads(err).get("error", {})
            subtype = error.get("subtype", "")
            if re.fullmatch(r"[a-z_]+", subtype):
                reason += f" ({subtype})"
            scopes = [s for s in error.get("missing_scopes", []) if isinstance(s, str) and re.fullmatch(r"[a-zA-Z0-9_:.-]{1,100}", s)]
            if scopes:
                reason += " missing_scopes=" + ",".join(scopes)
        except (ValueError, AttributeError, TypeError):
            pass
        raise ProcessFailure(reason)
    return out.decode("utf-8", errors="replace")
