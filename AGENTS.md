# AGENTS.md

## What this repo is

Two standalone Python 3 scripts — `add_model.py` (edits OpenCode's
`opencode.json`) and `sync_xcode_agents.py` (writes Xcode 26's ACP
registration plists). `README.md` is the canonical doc; update it when
behavior changes. The scripts are meant to be **copied into a target
project's `.opencode/scripts/`**, not run from here.

**Normative spec:** [`pythonp-opencode-xcode-acp.md`](pythonp-opencode-xcode-acp.md)
(in this repo's root) — full CLI tables, behavior algorithms, exit codes, and
the extension-integration contract. When changing script behavior, update the
spec too; when in doubt about intended behavior, the spec wins over README
prose.

## Toolchain constraints

- Python 3.9+, **standard library only** — no pip install, no manifest, no
  CI/lint/test config. Do not add dependencies or invent build tooling.
- No test suite. Verification checklist (spec §9): `ast.parse`/`py_compile`
  both scripts → `--help` renders → `sync --dry-run` against the real store
  is sane → mutation paths exercised against **scratch targets only**
  (`--config <tmp>/opencode.json --acp-dir <tmp>/ACP`) → idempotency re-run
  prints `Nothing to do.`/`No changes.` with zero new files →
  `grep -riE 'machine-name|IP'` over the scripts returns nothing.
- `add_model.py --sync` shells out to `sync_xcode_agents.py` in the same
  directory. Keep them co-located and their flag conventions consistent
  (`--config`, `--dry-run`, `--LMSTUDIO_AUTH_KEY`, `--acp-dir`).

## Design invariants (established in the original build session — do not break)

- **One key name only: `LMSTUDIO_AUTH_KEY`.** The user was emphatic: no
  per-machine or per-server key names (`DAGOBAH_LMSTUDIO_KEY`,
  `LMSTUDIO_LOCAL_AUTH_KEY` were explicitly rejected). Auth values are never
  written to `opencode.json` — only the env var name goes in config; the
  value comes from `--LMSTUDIO_AUTH_KEY`, the environment, or an existing
  registration.
- **No machine-specific names anywhere** — help text, docstrings, and docs
  use generic placeholders (`server.com`). Scripts must work on any network
  and any project.
- **Xcode has no registration API — verified, don't re-investigate.**
  `xcrun agent`/`mcpbridge` are only launchers; registration is handled by
  the `com.apple.dt.ExternalModelService` XPC service with no CLI. Maintaining
  the plist store directly is the only path.
- **Xcode renders no model picker for ACP agents.** The only lever is the
  registration's `OPENCODE_AGENT` env var, resolved by the project config's
  `"default_agent": "{env:OPENCODE_AGENT}"`. Project config takes precedence
  over `OPENCODE_CONFIG`, so alternate global configs are NOT a lever. When
  the env var is unset, sessions fall back to the built-in `build` agent.
- **Registrations must have `arguments: ["acp"]`** — `opencode` without args
  just prints help and exits (this is how hand-added entries were broken).
- **`--sync` always runs, even when the config is unchanged.** An earlier
  version's early-return on "No changes." silently skipped sync; do not
  reintroduce it. `--sync` without `--agent` auto-creates an agent named
  after the model key (intentional).
- **Exit codes are meaningful**: `die()` exits 1; sync exits 2 when Xcode is
  running, and `add_model.py` special-cases rc==2. Preserve them.

## Gotchas

- **Config discovery order** (both scripts): `--config` →
  `./.opencode/opencode.json` (the cwd project) →
  `<script_dir>/../opencode.json` (the `.opencode/scripts/` layout). If
  nothing is found, an interactive run offers to create a default config
  (`$schema` + `default_agent` placeholder); `--dry-run` and non-TTY runs
  die with instructions instead of creating anything. When testing from
  this repo's root, stand in a test-project directory or pass `--config`.
- **The real target is the user's machine**: sync writes plists under
  `~/Library/Developer/Xcode/CodingAssistant/ACP/` (private, undocumented
  Apple API; may change between Xcode releases). During development never
  apply without `--dry-run` or a scratch `--acp-dir`; `add_model.py
  --acp-dir` exists for exactly this. Sync also refuses to run while Xcode
  is running (quit-Xcode-first, exit code 2).
- **`add_model.py` preserves the config file's original text**: the custom
  `render_json` reuses unchanged values verbatim from the source so diffs
  stay surgical and formatting survives. Don't replace it with a plain
  `json.dump`. Writes are atomic (temp + rename) with timestamped `.bak-*`;
  config must stay strict JSON (`.jsonc` is deliberately refused).
- Sync upserts by matching the `OPENCODE_AGENT` env var (or the entry
  without it, as the base registration) and preserves Xcode-UI display names
  unless `--overwrite` — keep matching semantics stable or users lose
  registrations.
- **LM Studio private API is intentional**: `--list-models` queries
  `/api/v1/models` on the server root (not `/v1`) because only it reports
  every quant variant with full modelIDs (`qwen/x@8bit`). The
  OpenAI-compatible `/v1/models` fallback exists for non-LM-Studio servers.
  Don't "fix" the nonstandard endpoint.
- **`running: <cmd>` prints the full key** when `--LMSTUDIO_AUTH_KEY` is
  passed as a CLI flag (documented, spec §7.3 — known behavior, not a bug to
  silently "fix"). Logging contexts should prefer the `$LMSTUDIO_AUTH_KEY`
  env var. Exit codes are the control-flow API for any caller: never parse
  stdout for success/failure.
