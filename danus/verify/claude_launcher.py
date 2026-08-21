"""Cold-start Claude Code CLI launcher for the verify service — an alternative to
``launcher.run_codex_verification`` that runs the verifier on Claude (subscription
auth via ``claude -p``, the same mechanism ``danus.strategy``'s ``claude_code``
consult transport uses) instead of the OpenAI-Responses-compatible codex CLI.

Selected when ``DANUS_VERIFY_TRANSPORT=claude_code`` (see ``launcher.run_verification``).
Not free: metered against the same subscription credit pool the consult's
``claude_code`` transport draws on, just a different call site — see
``DANUS_VERIFY_CLAUDE_PRICE_IN`` / ``_OUT`` for the rate used to estimate spend
(cosmetic only; the account is billed by Anthropic directly, this repo does not
enforce a ceiling).

Unlike the consult transport (deliberately read-only: web search only, throwaway
cwd, isolated from the repo's own CLAUDE.md/MCP), the verifier needs real
capabilities: it must read the project fact graph (to check `fact_id` citations)
and write its verdict to a specific file — so this launcher grants Read/Glob/Grep/
Write plus the danus MCP gateway (role=verifier, exposes only
``search_arxiv_theorems``) and runs with ``cwd`` at the repo root so the contract's
repo-relative fact-graph paths (``runtime/projects/<PROJECT>/...``) resolve. It
still never grants Bash/Edit — the verifier only ever reasons, reads, and writes
one output file.

The verifier's full methodology (the contract normally split across
``agents/contracts/verifier.md`` + three codex-native skills under
``agents/skills/verify/*/SKILL.md``, loaded via codex's own skill mechanism) is
inlined into one system prompt here, since Claude Code does not auto-discover
codex skill manifests (``agents/openai.yaml``). If any of those four files change,
re-read them before assuming this prompt is still faithful — see
``_load_system_prompt``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from .launcher import (
    VERIFICATION_FILENAMES,
    _results_dir,
    _verification_path,
)

_HERE = Path(__file__).resolve().parent          # danus/verify/
_REPO_ROOT = _HERE.parent.parent                  # repo root

DEFAULT_CLAUDE_MODEL = "claude-opus-5"
DEFAULT_CLAUDE_PRICE_IN = 5.00   # $/1M input tokens — claude-opus-5 list price
DEFAULT_CLAUDE_PRICE_OUT = 25.00  # $/1M output tokens

# Same isolation rationale as the consult's claude_code transport: force the
# subscription (OAuth login), never a per-token API key or a custom proxy.
_SCRUB_ENV = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
)

# Read-only + one output file. No Bash, no Edit — the verifier reasons, reads the
# fact graph / glossary, optionally web-searches for external references, and
# writes exactly one JSON file.
_TOOLS = ["Read", "Glob", "Grep", "Write", "WebSearch", "WebFetch"]

_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _model() -> str:
    return os.environ.get("DANUS_VERIFY_CLAUDE_MODEL") or DEFAULT_CLAUDE_MODEL


def _effort() -> str:
    val = os.environ.get("DANUS_VERIFY_CLAUDE_EFFORT") or "max"
    if val not in _CLAUDE_EFFORTS:
        raise ValueError(f"DANUS_VERIFY_CLAUDE_EFFORT={val!r} must be one of {_CLAUDE_EFFORTS}")
    return val


def _claude_bin() -> str:
    return os.environ.get("DANUS_VERIFY_CLAUDE_BIN") or "claude"


def _timeout() -> Optional[float]:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_TIMEOUT_SECONDS")
    return float(raw) if raw else 1800.0


def _price_in() -> float:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_PRICE_IN")
    return float(raw) if raw else DEFAULT_CLAUDE_PRICE_IN


def _price_out() -> float:
    raw = os.environ.get("DANUS_VERIFY_CLAUDE_PRICE_OUT")
    return float(raw) if raw else DEFAULT_CLAUDE_PRICE_OUT


def _mcp_config() -> str:
    """Inline MCP config JSON for ``--mcp-config``: the danus gateway installed
    package, role=verifier (exposes only ``search_arxiv_theorems`` — read-only,
    same privilege the codex path grants via ``-c mcp_servers.danus=...``)."""
    return json.dumps({
        "mcpServers": {
            "danus": {
                "command": "python3",
                "args": ["-m", "danus.gateway"],
                "env": {"DANUS_ROLE": "verifier"},
            }
        }
    })


def _load_system_prompt() -> str:
    """Concatenate the verifier contract + its three skills into one self-contained
    system prompt (Claude Code does not load codex-native skill manifests). Raises
    if any source file is missing — fail loudly rather than silently running a
    stale/incomplete verifier."""
    contract = _REPO_ROOT / "agents" / "contracts" / "verifier.md"
    skill_dir = _REPO_ROOT / "agents" / "skills" / "verify"
    skills = [
        skill_dir / "verify-sequential-statements" / "SKILL.md",
        skill_dir / "check-referenced-statements" / "SKILL.md",
        skill_dir / "synthesize-verification-report" / "SKILL.md",
    ]
    missing = [str(p) for p in (contract, *skills) if not p.exists()]
    if missing:
        raise RuntimeError(f"claude verify launcher: missing source file(s): {missing}")
    parts = [contract.read_text(encoding="utf-8")]
    parts.append(
        "\n\n---\n\n"
        "The three skills below (`verify-sequential-statements`, "
        "`check-referenced-statements`, `synthesize-verification-report`) are the "
        "detailed procedure for the contract above's three-step workflow. Follow "
        "them in this order: sequential statement check, then reference check, "
        "then synthesis."
    )
    for skill_path in skills:
        parts.append(f"\n\n---\n\n{skill_path.read_text(encoding='utf-8')}")
    return "".join(parts)


def build_claude_prompt(run_id: str, statement: str, proof: str) -> str:
    output_path = _results_dir(run_id) / VERIFICATION_FILENAMES[0]
    return (
        f"Run_id: {run_id}. "
        f"Statement: {statement}. "
        f"Proof:\n{proof}\n\n"
        "Verify the above proof for the statement per your system prompt. "
        f"Write the verification JSON to this exact path: {output_path}."
    )


def build_claude_command(prompt_placeholder: str = "<prompt on stdin>") -> List[str]:
    """Build the argv (prompt goes on stdin, never argv — see run_claude_verification)."""
    return [
        _claude_bin(), "-p",
        "--model", _model(),
        "--effort", _effort(),
        "--output-format", "json",
        "--permission-mode", "bypassPermissions",
        "--system-prompt", _load_system_prompt(),
        "--setting-sources", "",
        "--mcp-config", _mcp_config(),
        "--strict-mcp-config",
        "--tools", *_TOOLS,
    ]


def run_claude_verification(run_id: str, statement: str, proof: str) -> Dict[str, Any]:
    """Spawn the cold-start Claude verifier; read back + return the verification
    JSON. Raises HTTPException 504 (timeout) / 500 (nonzero exit, no output, bad
    JSON, or a `claude -p` error envelope) — same contract as
    ``launcher.run_codex_verification`` so ``service.py`` can dispatch to either
    transparently."""
    results_dir = _results_dir(run_id)
    results_dir.mkdir(parents=True, exist_ok=True)
    log_path = results_dir / "log.md"

    prompt = build_claude_prompt(run_id=run_id, statement=statement, proof=proof)
    cmd = build_claude_command()
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_ENV}

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.time()
    with log_path.open("w", encoding="utf-8") as log_handle:
        log_handle.write(f"started_at_utc: {started_at}\n")
        log_handle.write(f"transport: claude_code (model={_model()}, effort={_effort()})\n")
        log_handle.write(f"command: {' '.join(cmd[:8])} ... (system prompt + mcp-config omitted)\n\n")
        log_handle.flush()
        try:
            completed = subprocess.run(
                cmd, input=prompt, cwd=str(_REPO_ROOT), env=env,
                capture_output=True, text=True, timeout=_timeout(), check=False,
            )
        except subprocess.TimeoutExpired as exc:
            log_handle.write(f"\nTIMEOUT after {exc.timeout}s\n")
            raise HTTPException(
                status_code=504,
                detail=f"claude -p verify timed out after {exc.timeout}s. See log at {log_path}",
            ) from exc
        dt = time.time() - t0
        log_handle.write(f"exit_code: {completed.returncode}\n")
        log_handle.write(f"duration_s: {dt:.1f}\n\n")
        log_handle.write("--- stdout ---\n")
        log_handle.write(completed.stdout or "")
        log_handle.write("\n--- stderr ---\n")
        log_handle.write(completed.stderr or "")

    if completed.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"claude -p verify failed with exit code {completed.returncode}. See log at {log_path}",
        )

    # The result envelope (--output-format json) is the last JSON line on stdout.
    parsed = None
    for ln in reversed([l for l in (completed.stdout or "").splitlines() if l.strip()]):
        try:
            parsed = json.loads(ln)
            break
        except json.JSONDecodeError:
            continue
    if parsed is not None:
        is_error = bool(parsed.get("is_error")) or parsed.get("subtype") not in (None, "success")
        if is_error:
            raise HTTPException(
                status_code=500,
                detail=f"claude -p verify returned an error envelope (subtype={parsed.get('subtype')!r}). See log at {log_path}",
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
