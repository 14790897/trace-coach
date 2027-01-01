"""LLM provider adapters for TraceCoach (pure standard library).

All HTTP calls use ``urllib`` with an explicit empty ``ProxyHandler({})`` so
environment proxies never redirect requests.  Anthropic base URL never reads
``ANTHROPIC_BASE_URL`` (prevents cc-switch / proxy cross-talk).  Error messages
redact the configured API key and ``sk-...`` token patterns.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Redact sk- style tokens (e.g. sk-abcdefghijklmnop, sk-proj-...) in error text.
_SK_PATTERN = re.compile(r"sk-[A-Za-z0-9_\-]{6,}")
_BEARER_PATTERN = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{6,}", re.IGNORECASE)


def _redact(text: str, api_key: str | None = None) -> str:
    s = str(text or "")
    if api_key and len(str(api_key)) >= 3:
        s = s.replace(str(api_key), "sk-***")
    s = _SK_PATTERN.sub("sk-***", s)
    s = _BEARER_PATTERN.sub(r"\1sk-***", s)
    return s


class LLMError(Exception):
    """Structured LLM failure with sanitized human-readable message.

    ``kind`` is typically one of: ``parse``, ``auth``, ``timeout``, ``http``,
    ``network``, ``config``, ``exec``.
    """

    def __init__(
        self,
        kind: str,
        status: int | None = None,
        provider: str = "",
        message: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self.kind = str(kind)
        self.status = status
        self.provider = provider or ""
        self.api_key = api_key  # used only for redaction, never formatted into output

        prefix = f"LLMError({self.kind}"
        if self.status is not None:
            prefix += f", status={self.status}"
        if self.provider:
            prefix += f", provider={self.provider}"
        prefix += ")"
        detail = _redact(message, api_key) if message else ""
        full = f"{prefix}: {detail}" if detail else prefix
        # Guarantee key never leaks even if kind/provider were misused.
        full = _redact(full, api_key)
        super().__init__(full)
        self.message = full

    def __str__(self) -> str:
        return self.message


def extract_json(text: Any) -> dict[str, Any]:
    """Extract the first top-level JSON object from model output.

    Strips ```json / ``` fences, tries direct ``json.loads`` first, then falls
    back to the substring from the first ``{`` to the last ``}``.  Anything that
    is not a JSON object raises ``LLMError('parse')``.
    """
    if isinstance(text, dict):
        return text
    if text is None or not isinstance(text, str):
        raise LLMError("parse", message=f"expected text JSON, got {type(text).__name__}")

    cleaned = text.strip().lstrip("\ufeff").strip()
    # Strip leading/trailing markdown code fences if present.
    fence_match = re.search(r"```(?:json|JSON)?\s*(.*?)```", cleaned, re.DOTALL)
    if fence_match:
        inner = fence_match.group(1).strip()
        candidates = [inner, cleaned]
    else:
        cleaned_no_fence = re.sub(r"^\s*```(?:json|JSON)?\s*", "", cleaned)
        cleaned_no_fence = re.sub(r"\s*```\s*$", "", cleaned_no_fence)
        candidates = [cleaned_no_fence, cleaned]

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            return obj
        raise LLMError("parse", message="JSON value is not an object")

    for base in (candidates[0], cleaned):
        start = base.find("{")
        end = base.rfind("}")
        if start != -1 and end > start:
            sub = base[start : end + 1]
            try:
                obj = json.loads(sub)
            except (json.JSONDecodeError, ValueError):
                obj = None
            if isinstance(obj, dict):
                return obj

    # Extra lenient fallback: decode first balanced JSON object even if trailing prose has braces.
    decoder = json.JSONDecoder()
    for base in candidates:
        pos = base.find("{")
        while pos != -1:
            try:
                obj, _ = decoder.raw_decode(base[pos:])
            except (json.JSONDecodeError, ValueError):
                pos = base.find("{", pos + 1)
                continue
            if isinstance(obj, dict):
                return obj
            pos = base.find("{", pos + 1)

    raise LLMError("parse", message="no valid JSON object found in model output")


def _direct_opener() -> urllib.request.OpenerDirector:
    # Empty proxy map -> never use HTTP_PROXY / HTTPS_PROXY / system proxies.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_timeout_exc(exc: BaseException) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return True
    msg = str(exc).lower()
    return "timed out" in msg or "timeout" in msg and isinstance(exc, urllib.error.URLError)


def _post_json(
    url: str,
    body: dict[str, Any],
    headers: dict[str, str],
    timeout_s: float,
    provider: str,
    api_key: str | None,
) -> dict[str, Any]:
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, data=payload, headers=hdrs, method="POST")
    opener = _direct_opener()
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        err_body = _redact(err_body[:600], api_key)
        if e.code in (401, 403):
            raise LLMError("auth", status=e.code, provider=provider, message=err_body or e.reason, api_key=api_key)
        if e.code == 400:
            raise LLMError("http", status=400, provider=provider, message=err_body or "HTTP 400", api_key=api_key)
        raise LLMError("http", status=e.code, provider=provider, message=err_body or f"HTTP {e.code}", api_key=api_key)
    except Exception as e:  # URLError / socket.timeout / TimeoutError / OSError
        if _is_timeout_exc(e):
            raise LLMError("timeout", provider=provider, message=f"request timed out after {timeout_s}s", api_key=api_key)
        raise LLMError("network", provider=provider, message=_redact(str(e), api_key), api_key=api_key)

    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as e:
        raise LLMError("parse", provider=provider, message=f"invalid response JSON: {_redact(str(e), api_key)}")
    if not isinstance(data, dict):
        raise LLMError("parse", provider=provider, message="response JSON is not an object")
    return data


class OpenAICompatProvider:
    """OpenAI-compatible ``/chat/completions`` adapter (Moonshot, DeepSeek, Qwen, etc.)."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        timeout_s: float = 30.0,
        name: str = "openai",
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        self.api_key = api_key or ""
        self.model = model
        self.base_url = base_url
        self.timeout_s = float(timeout_s)
        self.name = name
        self.extra_body = dict(extra_body) if extra_body else {}

    def _endpoint(self) -> str:
        base = (self.base_url or "").rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1") or base.endswith("/v4"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        url = self._endpoint()
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
        }
        body.update(self.extra_body)
        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            data = _post_json(url, body, headers, self.timeout_s, self.name, self.api_key)
        except LLMError as e:
            if e.status == 400 and "response_format" in body:
                # Retry once without response_format (some gateways reject it).
                body_retry = dict(body)
                body_retry.pop("response_format", None)
                data = _post_json(url, body_retry, headers, self.timeout_s, self.name, self.api_key)
            else:
                raise

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError("parse", provider=self.name, message=f"unexpected chat completion shape: {e}", api_key=self.api_key)
        return extract_json(content)


class AnthropicProvider:
    """Anthropic Messages API adapter (``/v1/messages``), never reads ANTHROPIC_BASE_URL."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://api.anthropic.com",
        timeout_s: float = 30.0,
        name: str = "anthropic",
    ) -> None:
        self.api_key = api_key or ""
        self.model = model
        self.base_url = base_url or "https://api.anthropic.com"
        self.timeout_s = float(timeout_s)
        self.name = name

    def _endpoint(self) -> str:
        base = (self.base_url or "").rstrip("/")
        if base.endswith("/v1/messages"):
            return base
        if base.endswith("/v1"):
            return base + "/messages"
        return base + "/v1/messages"

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        url = self._endpoint()
        body = {
            "model": self.model,
            "max_tokens": 2048,
            "temperature": 0.2,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        data = _post_json(url, body, headers, self.timeout_s, self.name, self.api_key)
        content = data.get("content")
        if not isinstance(content, list):
            raise LLMError("parse", provider=self.name, message="Anthropic response missing content list", api_key=self.api_key)
        texts = [
            str(block.get("text", ""))
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        if not texts:
            raise LLMError("parse", provider=self.name, message="Anthropic response has no text block", api_key=self.api_key)
        return extract_json("\n".join(texts))


class CodexCliProvider:
    """Adapter for local ``codex exec`` CLI in read-only sandbox."""

    def __init__(
        self,
        model: str | None = None,
        timeout_s: float = 120.0,
        codex_bin: str = "codex",
        name: str = "openai-codex",
    ) -> None:
        self.model = model
        self.timeout_s = float(timeout_s)
        self.codex_bin = codex_bin
        self.name = name

    def _cmd_prefix(self) -> list[str]:
        if isinstance(self.codex_bin, (list, tuple)):
            return [str(x) for x in self.codex_bin]
        if str(self.codex_bin).endswith(".py"):
            return [sys.executable, str(self.codex_bin)]
        return [str(self.codex_bin)]

    def _clean_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            env.pop(k, None)
        return env

    def complete_json(self, system_prompt: str, user_prompt: str) -> dict[str, Any]:
        prefix = self._cmd_prefix()
        env = self._clean_env()
        help_text = ""
        try:
            hp = subprocess.run(
                prefix + ["exec", "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(20.0, max(5.0, self.timeout_s)),
                env=env,
            )
            help_text = (hp.stdout or "") + "\n" + (hp.stderr or "")
        except subprocess.TimeoutExpired:
            raise LLMError("timeout", provider=self.name, message="codex exec --help timed out")
        except FileNotFoundError as e:
            raise LLMError("exec", provider=self.name, message=f"codex binary not found: {self.codex_bin}") from e
        except Exception as e:
            raise LLMError("exec", provider=self.name, message=_redact(str(e))) from e

        full_prompt = f"{system_prompt}\n\n{user_prompt}"
        with tempfile.TemporaryDirectory(prefix="tc_codex_") as tmpdir:
            out_file = os.path.join(tmpdir, "last_message.txt")
            cmd = list(prefix) + ["exec", "--sandbox", "read-only", "--skip-git-repo-check", "-C", tmpdir]
            supports_last = "--output-last-message" in help_text
            if supports_last:
                cmd += ["--output-last-message", out_file]
            if self.model:
                cmd += ["--model", str(self.model)]
            # Pass prompt via stdin ('-' reads stdin in codex exec).
            cmd.append("-")

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=tmpdir,
                env=env,
            )
            try:
                stdout, stderr = proc.communicate(input=full_prompt, timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass
                raise LLMError("timeout", provider=self.name, message=f"codex exec timed out after {self.timeout_s}s")

            text = ""
            if supports_last and os.path.exists(out_file):
                try:
                    text = Path(out_file).read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    text = ""
            if not text:
                text = (stdout or "").strip()

            try:
                return extract_json(text)
            except LLMError as e:
                if proc.returncode != 0:
                    msg = f"codex exited with code {proc.returncode}: {_redact((stderr or '')[-300:])} ({e.message})"
                    raise LLMError("exec", status=proc.returncode, provider=self.name, message=msg) from e
                raise


# Presets: spec aliases -> (canonical kind, base_url, env_key, default_model)
_PRESETS: dict[str, tuple[str, str, str, str]] = {
    "moonshot": ("openai", "https://api.moonshot.cn/v1", "MOONSHOT_API_KEY", "kimi-k3.2-flash"),
    "kimi": ("openai", "https://api.moonshot.cn/v1", "MOONSHOT_API_KEY", "kimi-k3.2-flash"),
    "deepseek": ("openai", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY", "deepseek-chat"),
    "qwen": ("openai", "https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY", "qwen-plus"),
    "aliyun": ("openai", "https://dashscope.aliyuncs.com/compatible-mode/v1", "DASHSCOPE_API_KEY", "qwen-plus"),
    "zhipu": ("openai", "https://open.bigmodel.cn/api/paas/v4", "ZHIPUAI_API_KEY", "glm-4-flash"),
    "glm": ("openai", "https://open.bigmodel.cn/api/paas/v4", "ZHIPUAI_API_KEY", "glm-4-flash"),
    "openai": ("openai", "https://api.openai.com/v1", "OPENAI_API_KEY", "gpt-4o-mini"),
    "minimax": ("openai", "https://api.minimaxi.com/v1", "MINIMAX_API_KEY", "MiniMax-M2.7"),
    "anthropic": ("anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY", "claude-sonnet-4-5"),
    "claude": ("anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY", "claude-sonnet-4-5"),
}


def _resolve_key(provider_name: str, explicit: str | None, env_names: list[str]) -> str:
    if explicit:
        return explicit
    for env in env_names:
        v = os.environ.get(env)
        if v:
            return v
    env_hint = " / ".join(env_names)
    raise LLMError("auth", provider=provider_name, message=f"missing API key: pass api_key or set environment variable {env_hint}")


def make_provider(
    spec: str,
    api_key: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float = 30.0,
) -> Any:
    """Create a provider from a preset alias or custom OpenAI-compatible spec."""
    if not isinstance(spec, str) or not spec.strip():
        raise LLMError("config", message="provider spec must be a non-empty string")
    key = spec.strip().lower()

    if key == "codex":
        effective_timeout = 120.0 if timeout_s == 30.0 else float(timeout_s)
        return CodexCliProvider(model=model, timeout_s=effective_timeout)

    if key in ("openai-compat", "newapi", "custom"):
        if not base_url:
            raise LLMError("config", provider=key, message=f"base_url is required for provider spec {spec!r}")
        resolved_key = _resolve_key(key, api_key, ["OPENAI_API_KEY", "TC_API_KEY"])
        if not model:
            raise LLMError("config", provider=key, message=f"model is required for provider spec {spec!r}")
        return OpenAICompatProvider(
            api_key=resolved_key,
            model=model,
            base_url=base_url,
            timeout_s=timeout_s,
            name=key,
        )

    preset = _PRESETS.get(key)
    if preset is None:
        known = sorted(set(_PRESETS.keys()) | {"codex", "openai-compat", "newapi", "custom"})
        raise LLMError("config", message=f"unknown provider spec {spec!r}; known: {', '.join(known)}")

    kind, default_base, env_key, default_model = preset
    resolved_key = _resolve_key(key, api_key, [env_key])

    if kind == "anthropic":
        return AnthropicProvider(
            api_key=resolved_key,
            model=model or default_model,
            base_url=base_url or default_base,
            timeout_s=timeout_s,
            name="anthropic",
        )

    return OpenAICompatProvider(
        api_key=resolved_key,
        model=model or default_model,
        base_url=base_url or default_base,
        timeout_s=timeout_s,
        name=key if key in ("moonshot", "deepseek", "openai", "minimax") else _canonical_name(key),
    )


def _canonical_name(alias: str) -> str:
    return {
        "kimi": "moonshot",
        "aliyun": "qwen",
        "glm": "zhipu",
        "claude": "anthropic",
    }.get(alias, alias)
