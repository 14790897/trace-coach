"""TraceCoach 对 lceda-pro CLI 的安全封装（纯标准库）。

安全约定：
- 只关闭 origin == 'cli' 且由当前实例创建（created_session_ids）的会话，除非显式 force=True
  且该会话仍为 origin == 'cli'。
- 任何情况下绝不关闭 origin == 'user' 的用户编辑器会话。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any, Optional


class CliError(Exception):
    """lceda-pro CLI 调用失败（含错误码与人类可读信息）。"""

    def __init__(self, message: str = "", code: str = "CLI_ERROR") -> None:
        super().__init__(message)
        self.message = str(message)
        self.code = str(code)

    def __str__(self) -> str:
        if self.code:
            return f"[{self.code}] {self.message}"
        return self.message


class CliNotFoundError(CliError):
    """找不到 lceda-pro 可执行文件。"""

    def __init__(self, message: str = "未找到 lceda-pro CLI", code: str = "CLI_NOT_FOUND") -> None:
        super().__init__(message, code=code)


class EdaOperationError(CliError):
    """invoke 脚本执行失败或业务逻辑返回 __tracecoach_error。"""

    def __init__(self, message: str = "EDA 操作失败", code: str = "EDA_OPERATION_ERROR") -> None:
        super().__init__(message, code=code)


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(p)))


def find_cli(cli_path: Optional[str] = None) -> str:
    """按优先级查找 lceda-pro：显式参数 > 环境变量 > PATH > 常见安装路径。

    显式参数和环境变量若给定非空字符串会直接采用（不在此处强制校验存在性，
    真正执行时若不存在会抛出 CliNotFoundError），便于测试与自定义安装位置。
    """
    if cli_path and str(cli_path).strip():
        p = os.path.expanduser(str(cli_path).strip())
        return shutil.which(p) or p

    env_p = os.environ.get("TRACECOACH_LCEDA_CLI", "").strip()
    if env_p:
        p = os.path.expanduser(env_p)
        return shutil.which(p) or p

    for name in ("lceda-pro", "lceda-pro.exe", "easyeda-pro", "easyeda-pro.exe"):
        found = shutil.which(name)
        if found:
            return found

    candidates: list[str] = []
    if os.name == "nt":
        for base in (
            r"C:\Program Files\lceda-pro",
            r"C:\Program Files (x86)\lceda-pro",
            os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "lceda-pro"),
        ):
            if base and not base.endswith(os.sep):
                candidates.extend([os.path.join(base, "lceda-pro.exe"), os.path.join(base, "lceda-pro")])
    else:
        candidates.extend(["/usr/bin/lceda-pro", "/usr/local/bin/lceda-pro"])
        if os.path.exists("/Applications"):
            candidates.append("/Applications/lceda-pro.app/Contents/MacOS/lceda-pro")

    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise CliNotFoundError("未找到 lceda-pro，可通过参数 cli_path 或环境变量 TRACECOACH_LCEDA_CLI 指定")


def _extract_json(stdout: str) -> dict[str, Any]:
    """从可能带前导空行/日志的 stdout 中提取首个 JSON 对象。"""
    text = stdout or ""
    idx = text.find("{")
    if idx < 0:
        raise CliError(f"CLI 输出不是有效 JSON: {text[:300]!r}", code="INVALID_JSON")
    decoder = json.JSONDecoder()
    try:
        obj, _ = decoder.raw_decode(text[idx:])
    except json.JSONDecodeError as exc:
        raise CliError(f"CLI JSON 解析失败: {exc}; 片段={text[idx:idx + 200]!r}", code="INVALID_JSON") from exc
    if not isinstance(obj, dict):
        raise CliError(f"CLI 返回的 JSON 不是对象: {type(obj).__name__}", code="INVALID_JSON")
    return obj


class LcedaCli:
    """lceda-pro 命令行客户端。"""

    def __init__(self, cli_path: Optional[str] = None, timeout: float = 90.0) -> None:
        self.cli_path = find_cli(cli_path)
        self.timeout = float(timeout)
        self.created_session_ids: set[str] = set()

    def run(self, args: list[str], input_text: Optional[str] = None, timeout: Optional[float] = None) -> dict:
        """执行 lceda-pro 子命令并解析 JSON 信封；ok 为 false 时抛 CliError。"""
        cmd = [self.cli_path] + [str(a) for a in args]
        budget = float(timeout) if timeout is not None else self.timeout
        popen_kwargs: dict[str, Any] = {
            "input": input_text,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": budget,
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            proc = subprocess.run(cmd, **popen_kwargs)
        except FileNotFoundError as exc:
            raise CliNotFoundError(f"无法执行 lceda-pro: {self.cli_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CliError(f"CLI 命令超时 ({budget:.0f}s): {' '.join(cmd[:3])}", code="TIMEOUT") from exc
        except OSError as exc:
            raise CliError(f"启动 CLI 失败: {exc}", code="SPAWN_ERROR") from exc

        payload = _extract_json(proc.stdout or "")
        if payload.get("ok") is False:
            err = payload.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or "CLI_ERROR")
                msg = str(err.get("message") or err)
            else:
                code, msg = "CLI_ERROR", str(err or payload)
            if code in ("CLI_NOT_FOUND", "NOT_FOUND"):
                raise CliNotFoundError(msg, code=code)
            raise CliError(msg, code=code)
        if proc.returncode != 0 and "ok" not in payload:
            raise CliError(
                f"CLI 退出码 {proc.returncode}: {(proc.stderr or '')[:300]}",
                code="NONZERO_EXIT",
            )
        return payload

    def doctor(self) -> dict:
        """探测常驻服务端连通性，返回带 ok 字段的信息字典。"""
        payload = self.run(["doctor"], timeout=min(self.timeout, 30.0))
        val = payload.get("value")
        if isinstance(val, dict):
            out = dict(val)
            out["ok"] = True
            return out
        return {"ok": True, "value": val}

    def list_sessions(self) -> list[dict]:
        """返回 session list 的 value 列表。"""
        payload = self.run(["session", "list"])
        val = payload.get("value")
        if isinstance(val, list):
            return [s for s in val if isinstance(s, dict)]
        if isinstance(val, dict) and isinstance(val.get("sessions"), list):
            return [s for s in val["sessions"] if isinstance(s, dict)]
        return []

    def open_session(
        self,
        path: Optional[str] = None,
        headless: bool = True,
        mode: Optional[str] = None,
        reuse: bool = False,
    ) -> str:
        """打开新会话（或按需复用本实例创建过的存活会话），返回 sessionId。"""
        target_path = _norm_path(path) if path else None
        if reuse:
            for s in self.list_sessions():
                sid = str(s.get("sessionId") or "")
                if not sid or sid not in self.created_session_ids:
                    continue
                if s.get("origin") != "cli" or s.get("status") != "alive":
                    continue
                sp = _norm_path(s["path"]) if s.get("path") else None
                if sp == target_path:
                    return sid

        args = ["open", "--headless", "true" if headless else "false"]
        if path:
            args += ["--path", os.path.abspath(os.path.expanduser(str(path)))]
        if mode:
            args += ["--mode", str(mode)]
        payload = self.run(args, timeout=max(self.timeout, 180.0))
        val = payload.get("value") or {}
        sid = val.get("sessionId") if isinstance(val, dict) else None
        if not sid:
            raise CliError(f"open 未返回 sessionId: {payload}", code="OPEN_FAILED")
        sid = str(sid)
        self.created_session_ids.add(sid)
        return sid

    def invoke(
        self,
        session_id: str,
        code: str,
        args: Optional[dict] = None,
        timeout_ms: int = 60000,
    ) -> Any:
        """通过 --code-file - 以 stdin 传 JS 源码执行，返回 value。

        - JS 内业务失败返回 {__tracecoach_error: '原因'} 时抛 EdaOperationError。
        - 顶层 ok=false（如 EXECUTION_ERROR / REQUEST_TIMEOUT）也统一转成 EdaOperationError
          （CLI 找不到或本地进程超时仍保留 CliNotFoundError / CliError）。
        """
        cmd = [
            "invoke",
            "--session",
            str(session_id),
            "--code-file",
            "-",
            "--timeout",
            str(int(timeout_ms)),
        ]
        if args is not None:
            cmd += ["--args", json.dumps(args, ensure_ascii=False)]
        budget = max(self.timeout, float(timeout_ms) / 1000.0 + 20.0)
        try:
            payload = self.run(cmd, input_text=code, timeout=budget)
        except CliNotFoundError:
            raise
        except CliError as exc:
            raise EdaOperationError(exc.message, code=exc.code) from exc

        val = payload.get("value")
        if isinstance(val, dict) and "__tracecoach_error" in val:
            raise EdaOperationError(str(val["__tracecoach_error"]), code="EDA_BUSINESS_ERROR")
        return val

    def close_session(self, session_id: str, destroy: bool = True, force: bool = False) -> bool:
        """安全关闭会话。绝不关闭 origin != 'cli' 的会话；非 force 时只关本实例创建的会话。"""
        sid = str(session_id)
        try:
            sessions = self.list_sessions()
        except CliError:
            return False

        entry = None
        for s in sessions:
            if str(s.get("sessionId")) == sid:
                entry = s
                break

        if entry is None:
            self.created_session_ids.discard(sid)
            return True
        if entry.get("origin") != "cli":
            return False
        if not force and sid not in self.created_session_ids:
            return False
        if entry.get("status") == "closed":
            self.created_session_ids.discard(sid)
            return True

        try:
            self.run(
                [
                    "session",
                    "close",
                    "--session",
                    sid,
                    "--destroy",
                    "true" if destroy else "false",
                ]
            )
        except CliError:
            return False
        self.created_session_ids.discard(sid)
        return True

    def close_created_session_fast(self, session_id: str, destroy: bool = True, timeout: float = 45.0) -> bool:
        """快速关闭**本实例 open_session 新创建**的会话（跳过很慢的全量 session list）。

        安全前提：created_session_ids 只由本类的 open_session 写入。因此不在集合内的 ID
        一律拒绝关闭（返回 False）。close_session() 保留带 list_sessions 复核的完整路径，
        供测试外部传入 ID 或需要 origin 复核时使用。
        """
        sid = str(session_id)
        if sid not in self.created_session_ids:
            return False
        try:
            self.run(
                ["session", "close", "--session", sid, "--destroy", "true" if destroy else "false"],
                timeout=timeout,
            )
        except CliError:
            return False
        self.created_session_ids.discard(sid)
        return True
