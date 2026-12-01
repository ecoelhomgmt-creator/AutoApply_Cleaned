"""Run model tasks through the selected local CLI harness and validate structured replies."""
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from jsonschema import ValidationError, validate

log = logging.getLogger("autoapply.llm")


class LLMError(RuntimeError):
    """A model call failed; the job should be retried later."""


class LLMUnavailable(LLMError):
    """Login, quota, or configured backend is unavailable."""


def executable() -> Optional[str]:
    override = os.environ.get("AUTOAPPLY_CODEX_PATH")
    if override:
        return override if Path(override).is_file() else None
    found = shutil.which("codex")
    if found:
        return found
    if os.environ.get("LOCALAPPDATA"):
        bundled = sorted(Path(os.environ["LOCALAPPDATA"], "OpenAI", "Codex", "bin")
                         .glob("*/codex.exe"), key=lambda f: f.stat().st_mtime)
        if bundled:
            return str(bundled[-1])
    return None


def _setting(key: str) -> str:
    """Settings > Advanced model name; blank when unset or unreadable."""
    try:
        from . import profile
        return str(profile.tuning(profile.load(), key) or "").strip()
    except Exception:
        return ""


def model_for(purpose: str = "writing") -> Optional[str]:
    if purpose == "answers":
        return _setting("answer_model") or os.environ.get("AUTOAPPLY_ANSWER_MODEL") or model_for("writing")
    key = "match_model" if purpose == "match" else "writing_model"
    return _setting(key) or os.environ.get(f"AUTOAPPLY_{key.upper()}") or None


def backend() -> str:
    return os.environ.get("AUTOAPPLY_MODEL_BACKEND", "codex").strip().lower()


def claude_executable() -> Optional[str]:
    override = os.environ.get("AUTOAPPLY_CLAUDE_PATH")
    if override:
        return override if Path(override).is_file() else None
    return shutil.which("claude")


def unavailable_reason() -> Optional[str]:
    kind = backend()
    if kind not in ("codex", "claude"):
        return "AUTOAPPLY_MODEL_BACKEND must be codex or claude; direct model APIs are not supported."
    if kind == "claude":
        if not claude_executable():
            return "Claude Code CLI not found. Install and sign in to claude, or set AUTOAPPLY_CLAUDE_PATH."
    elif not executable():
        return "Codex CLI not found. Install Codex and run codex login, or set AUTOAPPLY_CODEX_PATH."
    return None


def available() -> bool:
    return unavailable_reason() is None


def _prompt(instructions: str, prompt: str, facts: Optional[str],
            schema: Optional[Dict[str, Any]] = None) -> str:
    parts = [instructions]
    if facts:
        parts.append("CANDIDATE FACT BASE (the only candidate facts you may use):\n" + facts)
    parts.append("TASK:\n" + prompt)
    if schema:
        parts.append("Return one JSON object matching this schema exactly:\n" +
                     json.dumps(schema, ensure_ascii=False))
    parts.append("Do not use tools, inspect local files, or edit files. Return only the requested answer.")
    return "\n\n".join(parts)


def _classify_cli_failure(kind: str, detail: str) -> LLMError:
    low = detail.lower()
    if re.search(r"not logged in|not authenticated|authentication required|please log in|please login|"
                 r"please sign in|sign in with|run codex login|"
                 r"invalid.*(?:credential|token)|unauthorized", low):
        return LLMUnavailable(f"{kind.title()} CLI is not logged in; sign in to {kind}")
    if re.search(r"usage limit|rate limit|quota|too many requests|credit.*exhaust|limit reached|"
                 r"usage cap|out of.*credit|hit.*limit|exceeded.*limit", low):
        return LLMUnavailable(f"{kind.title()} usage limit reached; try again after it resets")
    return LLMError(f"{kind.title()} CLI failed; check the selected model and harness configuration")


def _run_cli(args: list, prompt: str, kind: str) -> str:
    # An empty working directory: the CLI never sees the profile, database or
    # account files that live in the app folder.
    # Strip AutoApply path hints so the CLI cannot navigate to a profile file â€”
    # the profile facts are already in the prompt; no env variable should reveal
    # where additional profile files live.  Scrubbing also prevents a two-person
    # installation from letting a CLI that reads the filesystem pick up the other
    # person's profile.yaml and mix it into the model's context.
    _SCRUB = frozenset({"AUTOAPPLY_HOME", "AUTOAPPLY_PROFILE", "AUTOAPPLY_DB"})
    clean_env = {k: v for k, v in os.environ.items() if k not in _SCRUB}
    with tempfile.TemporaryDirectory(prefix="autoapply-cli-") as cwd:
        try:
            result = subprocess.run(args, input=prompt, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", cwd=cwd,
                                    env=clean_env,
                                    timeout=int(os.environ.get("AUTOAPPLY_LLM_TIMEOUT", "240")),
                                    check=False)
        except FileNotFoundError as e:
            raise LLMUnavailable(f"{kind.title()} CLI is not installed or is not on PATH") from e
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"{kind.title()} CLI timed out") from e
    if result.returncode:
        detail = result.stderr + "\n" + result.stdout
        log.warning("%s CLI exited with code %s", kind, result.returncode)
        raise _classify_cli_failure(kind, detail)
    return result.stdout


def _codex_call(message: str, model: Optional[str], effort: str,
                schema: Optional[Dict[str, Any]], image: bytes = None) -> str:
    with tempfile.TemporaryDirectory(prefix="autoapply-llm-") as temp:
        answer = Path(temp) / "answer.txt"
        args = [executable() or "codex", "exec",
                "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                "--config", f"model_reasoning_effort={effort}",
                "--output-last-message", str(answer)]
        if model:
            args.extend(["--model", model])
        if image is not None:
            image_path = Path(temp) / "screen.png"
            image_path.write_bytes(image)
            args.extend(["--image", str(image_path)])
        if schema is not None:
            schema_path = Path(temp) / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            args.extend(["--output-schema", str(schema_path)])
        args.append("-")
        _run_cli(args, message, "codex")
        if not answer.exists():
            raise LLMError("Codex CLI returned no final answer")
        return answer.read_text(encoding="utf-8").strip()


def _claude_call(message: str, model: Optional[str], effort: str,
                 schema: Optional[Dict[str, Any]], image: bytes = None) -> str:
    args = [claude_executable() or "claude", "--print", "--output-format", "json",
            "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--no-session-persistence"]
    if model:
        args.extend(["--model", model])
    if schema is not None:
        args.extend(["--json-schema", json.dumps(schema)])
    if image is not None:
        args.extend(["--input-format", "stream-json"])
        content = [{"type": "text", "text": message},
                   {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                    "data": base64.b64encode(image).decode("ascii")}}]
        message = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
    raw = _run_cli(args, message, "claude")
    try:
        reply = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError("Claude Code returned invalid JSON output") from exc
    if not isinstance(reply, dict):
        raise LLMError("Claude Code returned an invalid result envelope")
    if reply.get("is_error"):
        raise _classify_cli_failure("claude", str(reply.get("result", "")))
    if schema is not None and "structured_output" in reply:
        return json.dumps(reply["structured_output"])
    answer = reply.get("result")
    if not isinstance(answer, str) or not answer.strip():
        raise LLMError("Claude Code returned no final answer")
    return answer.strip()


def _call(instructions, prompt, facts, effort, schema, purpose, image=None):
    reason = unavailable_reason()
    if reason:
        raise LLMUnavailable(reason)
    message = _prompt(instructions, prompt, facts, schema)
    invoke = _claude_call if backend() == "claude" else _codex_call
    return invoke(message, model_for(purpose), effort, schema, image)


def json_call(instructions: str, prompt: str, schema: Dict[str, Any],
              facts: str = None, effort: str = "medium", max_tokens: int = 8000,
              purpose: str = "writing", image: bytes = None) -> Dict[str, Any]:
    raw = _call(instructions, prompt, facts, effort, schema, purpose, image)
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as e:
        raise LLMError("Model returned invalid JSON") from e
    try:
        validate(result, schema)
    except ValidationError as e:
        raise LLMError(f"Model JSON failed schema validation: {e.message[:180]}") from e
    return result


def text_call(instructions: str, prompt: str, facts: str = None,
              effort: str = "medium", max_tokens: int = 8000,
              purpose: str = "writing") -> str:
    return _call(instructions, prompt, facts, effort, None, purpose)
