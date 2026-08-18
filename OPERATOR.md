# OPERATOR.md — durable operator profile & standing preferences

> Auto-loaded into every Claude Code session (`CLAUDE.md` imports it with
> `@OPERATOR.md`). It is the main agent's **long-term memory of the operator** —
> the things it learns by asking and must not forget when the session ends. Keep it
> short, factual, current; update in place (no duplicates). **No secrets here**
> (tokens/keys go to `config/*.env`, gitignored). This file is committed.
>
> On a fresh deployment this is the blank template — the `initialize` skill fills it.

## Operator
- **Name / how to address:** DM
- **Language:** Chinese (中文) — code/comments/skills stay English
- **Timezone:** Australia/Sydney (AEST/AEDT)

## Standing preferences
- **Notifications:** in-session — say it directly in the current conversation, no external channel needed
- **Spend ceiling (paid consult API):** `claude_code` consult transport draws on Fable 5 usage credits (separate pool from the Pro plan's normal quota, billed at $10/1M input + $50/1M output) — operator topped up $50 USD on 2026-08-18; warn as usage approaches this. Codex backend (OpenAI API, workers/verifier/renderers): operator topped up 10 AUD (~$6.5 USD) on 2026-08-18 as a first small test batch — warn as usage approaches this, and before recommending/making any further top-up.
- **Consult transport:** `claude_code` — operator's Claude subscription; chosen to avoid a second paid API key. Operator's explicit standing preference: wherever Claude can be used instead of OpenAI, use Claude — the codex backend (workers/verifier/renderers) is the one place this isn't possible (hard-wired to the OpenAI-compatible Responses API in `danus/codex.py`), which was confirmed before the operator agreed to pay for an OpenAI key.
- **worker roster:** default `high:3,xhigh:4` (not yet asked per-project)

## Per-project pointers
_(One line per live project → where its durable facts live. The project's own
problem lives under `runtime/projects/<project>/PROBLEM.md`, not here.)_

## Notes
- codex backend = OpenAI API (`config/codex.env`, key added 2026-08-18). Operator has no OpenAI subscription/ChatGPT login — the API path is BYO key, pay-as-you-go.
