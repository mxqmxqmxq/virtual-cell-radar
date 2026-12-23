"""用本机 Antigravity CLI（`agy`）代替云端 API 进行结构化打分。

走本机 Antigravity 登录账号（默认 Gemini Helium Medium），不需要 ANTHROPIC_API_KEY。
对外暴露和 anthropic.Anthropic / ClaudeCLIClient 相同形状的 `client.messages.create(...)`，
返回带一个 tool_use 块的响应，LLMScorer 与 NewsExtractor 可无缝复用全部校验、重试、熔断与缓存逻辑。
"""
from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from types import SimpleNamespace
from typing import Callable

DEFAULT_AGY_COMMAND = "agy"
DEFAULT_AGY_MODEL = "gemini-helium-medium"
DEFAULT_AGY_TIMEOUT = 180

_FATAL_HINTS = (
    "not logged in",
    "please login",
    "please run agy login",
    "agy login",
    "unauthenticated",
    "authentication",
    "unauthorized",
    "invalid api key",
    "permission denied",
    "forbidden",
    "account on hold",
    "account suspended",
    "quota exceeded",
    "out of quota",
    "quota exhausted",
    "insufficient quota",
    "usage limit",
    "invalid model selection",
    "is not recognized as a known model",
)

_DIRECT_JSON_NOTE = (
    "【执行约束】这是纯文本结构化抽取任务：严禁调用任何工具、严禁读写文件或执行命令、严禁联网搜索。"
    "请忽略提示中关于调用工具名的措辞，直接根据提供的内容按 --json-schema 输出唯一一个合法的 JSON 对象；"
    "中文字段用简洁中文自行撰写，不要大段抄录英文原文。"
)


class AgyCLIError(RuntimeError):
    def __init__(self, msg: str, fatal: bool = False):
        super().__init__(msg)
        # LLMScorer._is_fatal 认 status_code 401/403/404：致命错误本次运行立即熔断
        self.status_code = 401 if fatal else None
        self.fatal = fatal


def cli_available(command: str) -> bool:
    parts = shlex.split(command)
    return bool(parts) and shutil.which(parts[0]) is not None


def _is_fatal_message(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _FATAL_HINTS)


def _parse_json_output(out: str) -> dict | None:
    s = (out or "").strip()
    if not s:
        return None
    try:
        d = json.loads(s)
        if isinstance(d, dict):
            return d
    except json.JSONDecodeError:
        pass
    for line in reversed(s.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
            if isinstance(d, dict):
                return d
        except json.JSONDecodeError:
            continue
    return None


def _combine_prompt(system: str, user: str) -> str:
    parts = [_DIRECT_JSON_NOTE]
    if system and system.strip():
        parts.append(system.strip())
    if user and user.strip():
        parts.append("【待处理输入】\n" + user.strip())
    return "\n\n".join(parts)


class AgyCLIClient:
    def __init__(
        self,
        command: str = DEFAULT_AGY_COMMAND,
        timeout: int = DEFAULT_AGY_TIMEOUT,
        default_model: str = DEFAULT_AGY_MODEL,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ):
        self.command = command
        self.timeout = timeout
        self.default_model = default_model
        self.runner = runner
        self.messages = SimpleNamespace(create=self._create)

    def build_cmd(self, model: str, prompt: str, schema: dict) -> list[str]:
        # 注意：-p 必须使用 -p=...（紧贴等号），避免把后续 flag 吞成 prompt 或把以 - 开头的文本当成 flag
        return [
            *shlex.split(self.command),
            "--model", model,
            "--output-format", "json",
            "--disable-slash-commands",
            "--json-schema", json.dumps(schema, ensure_ascii=False),
            f"-p={prompt}",
        ]

    def _create(
        self,
        *,
        model: str | None = None,
        system: str = "",
        messages: list[dict],
        tools: list[dict],
        **_ignored,
    ) -> SimpleNamespace:
        user = messages[0]["content"]
        prompt = _combine_prompt(system, user)
        use_model = model or self.default_model
        cmd = self.build_cmd(use_model, prompt, tools[0]["input_schema"])
        try:
            r = self.runner(
                cmd,
                input="",
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
        except FileNotFoundError as e:
            raise AgyCLIError(f"找不到 agy 命令：{e}", fatal=True) from e
        except subprocess.TimeoutExpired as e:
            raise AgyCLIError(f"agy 调用超时（{self.timeout}s）", fatal=False) from e

        out = (r.stdout or "").strip()
        d = _parse_json_output(out)
        if r.returncode != 0:
            err_msg = str(d.get("error")) if isinstance(d, dict) and d.get("error") else ""
            raw_tail = ((r.stderr or "") + ("\n" if r.stderr and out else "") + out).strip()
            detail = (err_msg or raw_tail)[-300:]
            check_text = "\n".join(x for x in (err_msg, r.stderr or "", out) if x)
            raise AgyCLIError(
                f"agy 退出码 {r.returncode}: {detail}",
                fatal=_is_fatal_message(check_text),
            )
        if d is None:
            raise ValueError(f"agy 输出不是 JSON: {out[:120]}")

        status = str(d.get("status") or "").upper()
        if status != "SUCCESS" or d.get("is_error") or d.get("error"):
            msg = str(d.get("error") or d.get("response") or status)[:300]
            raise AgyCLIError(
                f"agy 返回错误 ({status or 'ERROR'}): {msg}",
                fatal=_is_fatal_message(msg),
            )

        so = d.get("structured_output")
        if not isinstance(so, dict):
            raise ValueError("agy 输出缺少 structured_output")

        return SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", input=so)],
            usage=d.get("usage"),
            duration_seconds=d.get("duration_seconds"),
        )
