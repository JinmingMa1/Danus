"""Claude API launcher for the verify service — an alternative to
``claude_launcher.run_claude_verification`` that authenticates with a direct
Anthropic API key (``client.beta.messages.tool_runner``) instead of spawning
the subscription-authenticated ``claude -p`` CLI.

Selected when ``DANUS_VERIFY_TRANSPORT=claude_api`` (see
``launcher.run_verification``). Same system prompt (the verifier contract +
its three skills, via ``claude_launcher._load_system_prompt``), same default
model (``claude-opus-5``), same output contract (writes exactly one JSON file,
which this launcher reads back from disk) as ``claude_launcher`` — only the
transport differs: per-token billing on your own key
(``DANUS_VERIFY_CLAUDE_API_KEY``, else ``ANTHROPIC_API_KEY``) instead of the
Pro/Max subscription's ``claude -p``. Built so verify (and, paired with the
consult ``claude_api`` transport, the whole Danus deployment) can run without
an active Claude subscription.

Tool surface: Read/Glob/Grep/Write are implemented here as native Python
functions (the CLI launcher gets these for free from Claude Code; the raw API
does not, so we supply them via the SDK's tool runner). WebSearch/WebFetch are
the Anthropic server-side tools (no local implementation needed). The danus
MCP gateway's ``search_arxiv_theorems`` (available to the ``claude_code``
path) is NOT yet wired in here — a known gap, see the module-level TODO below
— so this transport's verifier cannot look up published external theorems;
everything else (reading the fact graph, checking cited `fact_id`s, writing
the verdict) works the same as the subscription path.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import anthropic
from anthropic import beta_tool
from fastapi import HTTPException

from .claude_launcher import DEFAULT_CLAUDE_MODEL, _load_system_prompt, build_claude_prompt
from .launcher import VERIFICATION_FILENAMES, _results_dir, _verification_path

_HERE = Path(__file__).resolve().parent          # danus/verify/
_REPO_ROOT = _HERE.parent.parent                  # repo root

DEFAULT_CLAUDE_API_PRICE_IN = 5.00    # $/1M input tokens — claude-opus-5 list price
DEFAULT_CLAUDE_API_PRICE_OUT = 25.00  # $/1M output tokens
DEFAULT_MAX_TOKENS = 16000

_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# TODO: wire in the danus MCP gateway (role=verifier, search_arxiv_theorems)
# once a sync-compatible local-MCP connection pattern is verified against a
# real key — see claude_launcher._mcp_config for the claude_code-side
# equivalent. Left out for now rather than shipped untested.


def _model() -> str:
    return os.environ.get("DANUS_VERIFY_CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL


def _effort() -> str:
    val = os.environ.get("DANUS_VERIFY_CLAUDE_EFFORT") or "max"
    if val not in _CLAUDE_EFFORTS:
        raise ValueError(f"DANUS_VERIFY_CLAUDE_EFFORT={val!r} must be one of {_CLAUDE_EFFORTS}")
    return val


def _api_key() -> Optional[str]:
    return os.environ.get("DANUS_VERIFY_CLAUDE_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")


def _timeout() -> float:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_TIMEOUT_SECONDS")
    return float(raw) if raw else 1800.0


def _price_in() -> float:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_API_PRICE_IN")
    return float(raw) if raw else DEFAULT_CLAUDE_API_PRICE_IN


def _price_out() -> float:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_API_PRICE_OUT")
    return float(raw) if raw else DEFAULT_CLAUDE_API_PRICE_OUT


def _max_tokens() -> int:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_MAX_TOKENS")
    return int(raw) if raw else DEFAULT_MAX_TOKENS


# --------------------------------------------------------------------------
# Tools: Read/Glob/Grep/Write, scoped like the claude_code launcher — cwd is
# the repo root, no extra jail beyond that (the verifier contract itself
# governs which paths it should touch; same trust boundary as the
# claude_code path's `--tools Read Glob Grep Write`). Bash/Edit are
# deliberately absent, matching the claude_code launcher.
# --------------------------------------------------------------------------

def _resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else (_REPO_ROOT / p)


# Directories that are real (or huge/irrelevant) but must never be walked by
# Glob/Grep: envs, package caches, DB data dirs, and the verify-runs output
# tree itself (hundreds of per-run subdirs) all live under a gitignored
# runtime/ alongside the one thing verify actually needs to read from there
# (runtime/projects/<p>/{fact_graph,global_memory}/...) — so this is an
# explicit deny-list, not a gitignore-follow, since gitignore would also hide
# the fact graph. Root cause of the first pilot run's 287K-token blowup
# (2026-08-21): an unscoped Glob/Grep walked all ~68K files under /workspace,
# including runtime/venv and runtime/litellm-venv's site-packages.
_EXCLUDE_DIR_NAMES = {
    ".git", "__pycache__", "node_modules", "venv", ".venv",
    "litellm-venv", "opencode", "pgdata", "codex-home", "codex-npm",
    "node22", "tools", "verify-runs", "logs",
}
_MAX_MATCHES = 300
_MAX_CHARS = 40_000


def _excluded(p: Path) -> bool:
    return any(part in _EXCLUDE_DIR_NAMES for part in p.parts)


def _truncate(text: str, limit: int = _MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... (truncated, {len(text) - limit} more characters — narrow your pattern/path)"


@beta_tool
def Read(file_path: str, offset: int = 0, limit: int = 2000) -> str:
    """Read a text file from disk.

    Args:
        file_path: Absolute or repo-relative path to read.
        offset: 0-indexed line to start from.
        limit: Maximum number of lines to return.
    """
    target = _resolve(file_path)
    if not target.exists():
        return f"Error: file not found: {target}"
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    chunk = lines[offset:offset + limit]
    out = "\n".join(f"{i + offset + 1}\t{ln}" for i, ln in enumerate(chunk))
    return _truncate(out)


@beta_tool
def Glob(pattern: str, path: str = "") -> str:
    """Find files matching a glob pattern. Excludes venvs, package caches, DB
    data dirs, and this launcher's own run-output tree — those are noise, not
    project content.

    Args:
        pattern: Glob pattern, e.g. "runtime/projects/*/fact_graph/*.json".
        path: Base directory to search from (default: repo root).
    """
    base = _resolve(path) if path else _REPO_ROOT
    matches = sorted(str(p) for p in base.glob(pattern) if not _excluded(p))
    if not matches:
        return "(no matches)"
    if len(matches) > _MAX_MATCHES:
        shown = matches[:_MAX_MATCHES]
        return "\n".join(shown) + f"\n... ({len(matches) - _MAX_MATCHES} more matches not shown — narrow your pattern)"
    return "\n".join(matches)


@beta_tool
def Grep(pattern: str, path: str = "", glob: str = "**/*") -> str:
    """Search file contents with a regular expression. Excludes venvs,
    package caches, DB data dirs, and this launcher's own run-output tree.

    Args:
        pattern: Regular expression to search for.
        path: Base directory to search from (default: repo root).
        glob: Glob restricting which files under `path` are searched.
    """
    base = _resolve(path) if path else _REPO_ROOT
    rx = re.compile(pattern)
    hits: List[str] = []
    for fp in base.glob(glob):
        if not fp.is_file() or _excluded(fp):
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if rx.search(line):
                hits.append(f"{fp}:{lineno}:{line}")
        if len(hits) > _MAX_MATCHES:
            break
    if not hits:
        return "(no matches)"
    if len(hits) > _MAX_MATCHES:
        hits = hits[:_MAX_MATCHES]
        hits.append(f"... (more matches not shown — narrow your pattern/glob)")
    return _truncate("\n".join(hits))


@beta_tool
def Write(file_path: str, content: str) -> str:
    """Write content to a file, creating parent directories as needed.

    Args:
        file_path: Absolute or repo-relative path to write.
        content: Full file content to write.
    """
    target = _resolve(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Wrote {len(content)} bytes to {target}"


_SERVER_TOOLS = [
    {"type": "web_search_20260209", "name": "web_search"},
    {"type": "web_fetch_20260209", "name": "web_fetch"},
]


def run_claude_api_verification(run_id: str, statement: str, proof: str) -> Dict[str, Any]:
    """Run the verifier over the Claude API (tool runner); read back + return
    the verification JSON. Raises HTTPException 504 (timeout) / 500 (no key
    configured, no output, bad JSON) — same contract as
    ``claude_launcher.run_claude_verification`` and
    ``launcher.run_codex_verification`` so ``service.py`` can dispatch to any
    of the three transparently."""
    api_key = _api_key()
    if not api_key:
        raise HTTPException(
            status_code=500,
            detail="Anthropic verify key not set (set DANUS_VERIFY_CLAUDE_API_KEY "
                   "or ANTHROPIC_API_KEY, or use DANUS_VERIFY_TRANSPORT=claude_code/codex)",
        )

    results_dir = _results_dir(run_id)
    results_dir.mkdir(parents=True, exist_ok=True)
    log_path = results_dir / "log.md"

    system_prompt = _load_system_prompt()
    prompt = build_claude_prompt(run_id=run_id, statement=statement, proof=proof)
    model = _model()
    effort = _effort()
    timeout_s = _timeout()

    client = anthropic.Anthropic(api_key=api_key, timeout=timeout_s)
    tools = [Read, Glob, Grep, Write, *_SERVER_TOOLS]

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.time()
    usage_in = 0
    usage_out = 0
    last_message = None

    with log_path.open("w", encoding="utf-8") as log_handle:
        log_handle.write(f"started_at_utc: {started_at}\n")
        log_handle.write(f"transport: claude_api (model={model}, effort={effort})\n\n")
        log_handle.flush()

        try:
            runner = client.beta.messages.tool_runner(
                model=model,
                max_tokens=_max_tokens(),
                system=system_prompt,
                output_config={"effort": effort},
                tools=tools,
                messages=[{"role": "user", "content": prompt}],
            )
            for message in runner:
                last_message = message
                if message.usage is not None:
                    usage_in += message.usage.input_tokens or 0
                    usage_out += message.usage.output_tokens or 0
                log_handle.write(
                    f"turn stop_reason={message.stop_reason} "
                    f"in={message.usage.input_tokens if message.usage else '?'} "
                    f"out={message.usage.output_tokens if message.usage else '?'}\n"
                )
                for block in message.content:
                    if getattr(block, "type", None) == "tool_use":
                        log_handle.write(f"  tool_call: {block.name} {json.dumps(block.input)[:300]}\n")
                    elif getattr(block, "type", None) == "text" and block.text:
                        log_handle.write(f"  text: {block.text[:300]}\n")
                log_handle.flush()
                if time.time() - t0 > timeout_s:
                    raise TimeoutError(f"claude_api verify exceeded {timeout_s}s")
        except TimeoutError as exc:
            log_handle.write(f"\nTIMEOUT: {exc}\n")
            raise HTTPException(
                status_code=504,
                detail=f"claude_api verify timed out after {timeout_s}s. See log at {log_path}",
            ) from exc
        except anthropic.APIError as exc:
            log_handle.write(f"\nANTHROPIC API ERROR: {exc}\n")
            raise HTTPException(
                status_code=500,
                detail=f"claude_api verify failed: {exc}. See log at {log_path}",
            ) from exc

        dt = time.time() - t0
        cost = usage_in / 1_000_000 * _price_in() + usage_out / 1_000_000 * _price_out()
        log_handle.write(
            f"\nduration_s: {dt:.1f}\ninput_tokens: {usage_in}\noutput_tokens: {usage_out}\n"
            f"estimated_cost_usd: {cost:.4f}\n"
        )
        if last_message is not None and last_message.stop_reason == "refusal":
            log_handle.write("\nREFUSAL\n")
            raise HTTPException(
                status_code=500,
                detail=f"claude_api verify was refused by the model. See log at {log_path}",
            )

    verification_path = _verification_path(run_id)
    if verification_path is None:
        expected = results_dir / VERIFICATION_FILENAMES[0]
        raise HTTPException(
            status_code=500,
            detail=f"verification output was not found at {expected}. See log at {log_path}",
        )
    try:
        payload = json.loads(verification_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"verification output at {verification_path} is not valid JSON",
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=500,
            detail=f"verification output at {verification_path} must be a JSON object",
        )
    return payload
