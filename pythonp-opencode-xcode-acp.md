# OpenCode ↔ Xcode ACP — Script Specification

**Status:** normative for `sync_xcode_agents.py` and `add_model.py` (v1, 2026-12)
**Audience:** developers building an Xcode extension (or any tooling) that drives these scripts
**Runtime:** macOS, Xcode 26 (external-agent / ACP support), Python 3.9+ (standard library only — no pip dependencies)

---

## 1. Purpose

Xcode 26's coding assistant can run external agents over ACP (Agent Client
Protocol). OpenCode ships an ACP entry point (`opencode acp`). This project
provides two terminal scripts that close the gaps between OpenCode and Xcode:

1. **`sync_xcode_agents.py`** — registers OpenCode agents into Xcode's
   external-agent store so each agent appears as a selectable Xcode agent.
2. **`add_model.py`** — edits the OpenCode config (`.opencode/opencode.json`):
   adds/updates providers, models, and agents, with an optional `--sync`
   pass-through to the Xcode store.

Why scripts and not UI:

- Xcode exposes **no CLI or API** for external-agent registration
  (verified: no `xcrun` surface; the `com.apple.dt.ExternalModelService` XPC
  has no CLI). Registrations are plists in an internal store that the scripts
  maintain directly.
- This Xcode build renders **no model picker** for ACP agents — the agent *is*
  the model. The only per-conversation lever is the registration's
  **Environment Variables**, so one registration is created per OpenCode agent.
- `OPENCODE_CONFIG` (global config) has lower precedence than the project's
  `opencode.json`, so per-registration config switching is impossible. Instead
  the project config contains `"default_agent": "{env:OPENCODE_AGENT}"` and
  each registration sets `OPENCODE_AGENT` to its agent id.

An Xcode extension consumes these scripts as black boxes via
`Process`/subprocess. This document is the contract that such an extension may
rely on.

## 2. Components and data flow

```
                 .opencode/opencode.json            ~/Library/Developer/Xcode/
                 (source of truth, edited by        CodingAssistant/ACP/
                  add_model.py)                      (Xcode's registration store,
                          │                            edited by sync_xcode_agents.py)
   terminal / extension   │  providers, models, agents      │
        │                 ▼                                 │
        ├──────────►  add_model.py  ───────────────────────►│  one registration per agent:
        │                  │  --sync (subprocess)           │    <UUID>.plist
        │                  ▼                                │    { agent, arguments,
        │            sync_xcode_agents.py ─────────────────►│      environment, name }
        │                                                    ▼
        └──► --list-models ──► LM Studio / OpenAI-compatible server (read-only)
                                                                    Xcode reads the store
                                                                    at launch / Settings
                                                                    → Intelligence.
```

Both scripts are self-contained and portable to any project by copying them
into `<project>/.opencode/scripts/`. Config discovery (first hit wins):

1. `--config PATH` (explicit)
2. `./.opencode/opencode.json` — the project the script is run from
3. `<script dir>/../opencode.json` — the `.opencode/scripts/` layout

If none exists, an interactive session is offered the choice to create
`./.opencode/opencode.json` with a minimal default (`$schema` +
`default_agent: "{env:OPENCODE_AGENT}"`, per the project-config location at
https://opencode.ai/docs/config/); after creating it, the script prints
example next-step commands (list models / create provider+model+agent —
for `sync_xcode_agents.py`, then rerunning it). `--dry-run` never creates
it; non-interactive sessions die (exit 1) listing the paths tried and the
template to create manually.

## 3. Data contracts

### 3.1 `.opencode/opencode.json` (strict JSON only)

Fields the scripts read/write:

| Field | Shape | Used by |
|---|---|---|
| `model` | `"provider/key"` | root default model; set by `add_model.py --make-default` / `--default-to` |
| `default_agent` | `"{env:OPENCODE_AGENT}"` | required for the per-registration lever to work; `add_model --default-agent` can replace it |
| `providers.<id>.name` | string | display name |
| `providers.<id>.env` | `["VAR_NAME", ...]` | names of env vars the provider needs (auth keys live in the *process env*, never in this file) |
| `providers.<id>.package` | string | new providers default to `@opencode/ai/providers/openai-compatible` |
| `providers.<id>.settings.baseURL` | string | e.g. `http://127.0.0.1:1234/v1` |
| `providers.<id>.models.<key>.name` | string | display name (also the Xcode registration name, via `sync`) |
| `providers.<id>.models.<key>.modelID` | string | identifier sent to the provider; full quant variant for LM Studio (e.g. `recursivesi/flint@q8_0`) |
| `providers.<id>.models.<key>.limit` | `{"context": N, "output": N}` | optional |
| `providers.<id>.models.<key>.capabilities` | `{"tools": bool, "input": [...], "output": [...]}` | optional |
| `agents.<id>.mode` | string | default `"all"` |
| `agents.<id>.model` | `"provider/key"` | required for `sync` to register the agent |
| `agents.<id>.description` / `system` | string | optional |

Invariants:

- The file must parse as **strict JSON**. `.jsonc` / comments are refused
  (never silently stripped).
- The auth key value is **never written into this file**.

### 3.2 Xcode ACP registration store

- **Location:** `~/Library/Developer/Xcode/CodingAssistant/ACP/`
  (overridable per invocation via `--acp-dir`; the default is never hardcoded
  elsewhere).
- **One XML plist per registration**, named `<UUID-UPPER>.plist`. The UUID
  filename is the registration's identity and is **stable across updates**.
- **Plist schema** (top-level keys, XML format):

  | Key | Type | Value |
  |---|---|---|
  | `agent` | string | absolute path to the agent binary (default `/opt/homebrew/bin/opencode`) |
  | `arguments` | [string] | `["acp"]` |
  | `environment` | {string: string} | `OPENCODE_AGENT` (agent id; **absent** on the base entry) and `LMSTUDIO_AUTH_KEY` (when a token is available) |
  | `name` | string | display name; managed entries use the prefix `OpenCode – ` |

- **OpenCode-registration recognition:** a registration is managed if and only
  if its `agent` value equals the `--agent` path or ends with `opencode`.
  Registrations of other tools are never read-modified or pruned.

### 3.3 Backups

| Writer | Backup |
|---|---|
| `sync_xcode_agents.py` | full copy of the ACP dir to a sibling `~/Library/Developer/Xcode/CodingAssistant/ACP-backup-<YYYYmmdd-HHMMSS>/`, created once before the first plist write |
| `add_model.py` | `<config>.bak-<YYYYmmdd-HHMMSS>` written alongside the config before each write |

Both are skippable with `--no-backup`.

## 4. `sync_xcode_agents.py` — specification

### 4.1 CLI

| Flag | Default | Meaning |
|---|---|---|
| `--config PATH` | discovery order (§2): `./.opencode/opencode.json`, then `<script dir>/../opencode.json`; offers to create a default if missing | OpenCode config to read |
| `--acp-dir PATH` | `~/Library/Developer/Xcode/CodingAssistant/ACP` | registration store to maintain |
| `--agent PATH` (alias `--bin`) | `/opt/homebrew/bin/opencode` | binary path registered with Xcode |
| `--dry-run` | off | print the plan only; write nothing (works while Xcode runs) |
| `--prune` | off | also delete OpenCode registrations no longer in the config |
| `--overwrite` | off | rewrite display name, agent path, arguments, and environment of matched entries (default: keep the display name and any user-set env vars) |
| `--LMSTUDIO_AUTH_KEY KEY` | — | token source #1 (see 4.3) |
| `--no-backup` | off | skip the ACP dir backup |
| `--force` | off | apply even if Xcode is running |

### 4.2 Behavior (algorithm)

1. Resolve the config (§2 discovery; interactive offer to create a default
   when missing — except under `--dry-run` or non-interactively, where it
   dies 1). Die 1 if the config has no `agents` block.
2. Load the ACP dir (die 1 if it does not exist — the user must add one agent
   in Xcode → Settings → Intelligence first, or pass `--acp-dir`).
3. Scan `*.plist`; keep only OpenCode registrations (3.2).
4. Resolve the auth token (4.3); warn if none.
5. Build the desired set: **one base entry** (`name: "OpenCode"`, no
   `OPENCODE_AGENT`) + one entry per config agent that has a `model`
   (agents without `model` are skipped with a warning). Desired display name =
   `OpenCode – ` + the model's configured display name (or the model key).
6. Match desired → existing, in scan order:
   - base ← first existing registration **without** `OPENCODE_AGENT` (regardless of display name);
   - agent `X` ← first existing registration with `OPENCODE_AGENT == X`.
   Unmatched existing OpenCode registrations are **stale**.
7. Compute actions: `create` (no match), `update` (matched but different),
   `ok` (matched and identical). With `--prune` (non-dry-run), stale entries
   become `prune` actions.
8. Report (4.4). If nothing to do: print `Nothing to do.`, exit 0.
   If `--dry-run`: print `(dry run — no changes written)`, exit 0.
9. **Xcode guard:** if Xcode is running and not `--force`: exit **2** with an
   error (the guard runs *after* the dry-run path, so previews are always safe).
10. Back up (3.3), then apply the plan, printing one line per action.
11. Footer: `done. Open Xcode → Settings → Intelligence to verify, then start NEW conversations to use the agents.`

Environment construction per entry: start from the existing `environment`
(merge) unless `--overwrite` (fresh dict); set `OPENCODE_AGENT` for non-base
entries; set `LMSTUDIO_AUTH_KEY` whenever a token is available.

### 4.3 Token resolution

`LMSTUDIO_AUTH_KEY` value, first hit wins:

1. `--LMSTUDIO_AUTH_KEY <key>`
2. `$LMSTUDIO_AUTH_KEY` in the script's environment
3. the first `LMSTUDIO_AUTH_KEY` value found in any existing registration

No token → warning; entries are written **without** the key.

### 4.4 Output format (annotated)

```
config: /abs/path/.opencode/opencode.json     ← header block (stable lines)
store:  /Users/<u>/Library/Developer/Xcode/CodingAssistant/ACP
agent:  /opt/homebrew/bin/opencode
token:  LMSTUDIO_AUTH_KEY found (cli|env|store|MISSING)

  [create] OpenCode – Qwen 3.5 9B (dagobah)  [dag9]  (new uuid)    ← plan lines
  [update] OpenCode - Qwen 3.8 27B 8-bit  [deep]  (DA8C…)          ←   action padded to 6 cols
  [    ok] OpenCode – Flint 40B (4-bit)  [flintQ4]  (33FD…)        ←   label + (uuid|new uuid)

  stale OpenCode registrations (unmatched by the config):           ← only when stale exist
    - 94CE…  "OpenCode (default)"  args=['acp']
    (rerun with --prune to remove them)                             ← omitted when --prune

Nothing to do.                                                      ← or one of:
(dry run — no changes written)
backup: /…/ACP-backup-20261205-153339                               ← before first write
  created 7452…plist  OpenCode  [base]                              ← one line per written entry
  updated …
  pruned  …
done. Open Xcode → Settings → Intelligence to verify, …
```

stdout is human-oriented: an extension **may** display it verbatim but must
not parse it for control flow (use exit codes; §7.2).

### 4.5 Exit codes

| Code | Meaning |
|---|---|
| 0 | success — including `Nothing to do.` and `--dry-run` |
| 1 | error (missing/invalid config, missing ACP dir, I/O failure) |
| 2 | Xcode is running and `--force` was not given |

### 4.6 Guarantees

- **Idempotent:** a second run with no changes reports `Nothing to do.` and
  writes nothing.
- **Stable identity:** matched entries keep their UUID; no duplicate base
  entries are ever created (name-independent base match).
- **Scope:** only OpenCode registrations (3.2) are modified/pruned.
- **Dry-run purity:** `--dry-run` performs zero writes and is unaffected by
  the Xcode-running guard.

## 5. `add_model.py` — specification

### 5.1 CLI

| Flag | Default | Meaning |
|---|---|---|
| `--config PATH` | discovery order (§2): `./.opencode/opencode.json`, then `<script dir>/../opencode.json`; offers to create a default if missing | config to edit |
| `--provider ID` | **required** | provider id (e.g. `lmstudio`, or a custom id) |
| `--create-provider [ID]` | — | create the provider; bare form uses `--provider`'s id. Built-in ids get a models-only extension block unless `--force` (§5.2 step 3) |
| `--baseURL URL` | `http://127.0.0.1:1234/v1` | for new providers |
| `--package PKG` | `@opencode/ai/providers/openai-compatible` | provider package for new providers |
| `--env VAR` | `LMSTUDIO_AUTH_KEY` | auth env var name for a new provider; `""` = keyless |
| `--provider-name NAME` | — | display name for a new provider |
| `--modelID MODELID` | required (unless `--list-models` or `--default-to`) | provider-side model identifier (full variant, e.g. `qwen/qwen4-35b-a3b@q4_k_m`) |
| `--key KEY` | last segment of `--modelID` | config key under `models` |
| `--name NAME` | model's name from the server (best-effort), else the key | display name |
| `--context N` / `--output N` | context: server-reported (best-effort) | `limit` values |
| `--tools` / `--vision` | off | set `capabilities` |
| `--agent ID` | with `--sync`: the model key | create/update an agent pinned to `provider/<key>` |
| `--agent-desc TEXT` | the model name | agent description |
| `--agent-mode MODE` | `all` | agent mode |
| `--agent-system TEXT` | — | agent system prompt |
| `--default-agent ID` | — | set root `default_agent` (warns when replacing an `{env:…}` placeholder) |
| `--make-default` | off | make the model added/updated by this command the root `model` (`"<provider>/<key>"`) |
| `--default-to KEY` | — | standalone: set root `model` to existing config key `KEY` (`"<provider>/KEY"`); `--modelID` not required; mutually exclusive with `--make-default`/`--agent`/`--default-agent` |
| `--LMSTUDIO_AUTH_KEY KEY` | — | key value for `--list-models` and forwarded to `--sync`; **never written to the config** |
| `--list-models` | off | list the provider's models, then exit (read-only) |
| `--dry-run` | off | print a unified diff; write nothing (applies to `--sync` too) |
| `--no-backup` | off | skip the config backup |
| `--force` | off | allow overriding the built-in provider id or an existing provider's settings |
| `--sync` | off | run `sync_xcode_agents.py` afterwards (also when the config is unchanged) |
| `--acp-dir PATH` | — | forwarded to `sync` (test against a scratch store) |

### 5.2 Behavior

1. Resolve the config (§2 discovery). Load as **strict JSON** (die 1
   otherwise — `.jsonc` is refused with an explanatory error).
2. `--list-models` (read-only path, exits before any mutation):
   - `GET {baseURL}/models` (OpenAI-compatible; Bearer key when available).
     HTTP 401 → die 1 with a hint (local LM Studio: the built-in provider uses
     the token in `~/.local/share/opencode/auth.json`, which generic providers
     cannot read — pass the same token via `--LMSTUDIO_AUTH_KEY`).
   - Best-effort second call to LM Studio's private `GET {server}/api/v1/models`
     (same host, `/v1` stripped). When available, prints one block per model
     with every quant **variant as a full `modelID`**, `*` on the selected
     variant, plus display name, params, `ctx=`, and `tools`/`vision`
     capabilities. The API reports `format` per model only (it mirrors the
     selected variant), so a uniform model gets one `[mlx]`/`[gguf]` tag in
     its header (omitted when the API reports none); when a model's variants
     span formats (e.g. Qwen4 with both GGUF `@q4_k_m` and MLX `@4bit`
     variants), the header carries no tag and each variant line is tagged
     instead, classified from its quant suffix (heuristic: `q*`/`iq*` = GGUF,
     `*bit`/`fp*`/`nvfp*` = MLX; unknown suffixes stay untagged). Rows the
     private API doesn't cover (e.g. LM Studio draft models, which have no
     variant entry) are appended below the blocks as plain-table leftovers —
     a single unmatched row no longer discards the whole enriched listing.
     The plain table `modelID  max_context  name` is printed instead only when
     the endpoint is absent (non-LM-Studio servers) or no row matches.
   - For providers whose config lists `env`, a key is **required**: if none is
     available (`--LMSTUDIO_AUTH_KEY` → shell env) the script dies 1:
     `error: an auth key is required for …`.
3. Provider resolution: missing provider → die 1 suggesting
   `--create-provider`. `--create-provider` on a **built-in id** (the set is
   `{"lmstudio"}`) that is absent from the config creates a minimal
   models-only extension block (`{"models": {}}` — no `package`/`baseURL`/
   `env`; OpenCode merges config models into the built-in provider, keeping
   its auth store and model discovery; provider-level flags are ignored,
   with a `note:` line printed). Existing built-in + `--create-provider`
   without `--force` → die 1; with `--force` (absent or existing) → the full
   generic block, which shadows the built-in (auth switches to the provider
   `env` var). Custom ids are unchanged: absent → full generic block (die 1
   when `--env` is non-empty and no key is available, require_key as in 2);
   existing + `--create-provider` without `--force` → die 1.
   `--default-to KEY` (standalone; mutually exclusive with `--make-default`,
   `--agent`, `--default-agent`): validate KEY exists under the provider's
   `models` (die 1 listing the available keys otherwise), set root `model`
   to `<provider>/KEY`, and skip the model/agent steps entirely.
4. Model entry: key = `--key` or last `--modelID` segment; name = `--name`,
   else the server's display name (best-effort, §5.2/5; quant suffix appended
   when the model has multiple variants), else the key; `limit.context` =
   `--context` or the server-reported context (best-effort). Replacing a
   differing existing entry prints a `note: replacing existing model …` line.
   With `--make-default`, the root `model` is set to `<provider>/<key>` after
   the entry is written.
5. Agent: `--agent` (or, with `--sync` and no `--agent`, the model key — a
   `note:` line is printed the first time one is auto-created). Sets
   `mode`, `model: "<provider>/<key>"`, and `description` (only when absent
   unless `--agent-desc` is given).
6. Report/apply:
   - config unchanged + no `--sync` → `No changes.`, exit 0;
   - config unchanged + `--sync` → `No config changes.` and proceed to sync;
   - changed + `--dry-run` → unified diff + `(dry run — no changes written)`;
     with `--sync`, the sync itself also runs with `--dry-run`;
   - changed → backup (3.3), **atomic write** (temp file + rename, mode
     preserved), `updated: <path>`.
   - Rendering is **surgical**: unchanged values are re-serialized from the
     original file text (2-space-indented files only), so diffs show only
     actual changes; other formatting is fully re-serialized.
7. `--sync`: invokes `sync_xcode_agents.py` (same directory) via the same
   Python interpreter, forwarding `--config`, `--LMSTUDIO_AUTH_KEY` (when
   passed on the CLI), `--acp-dir`, and `--dry-run`. The invoked command line
   is printed as `running: <cmd>` (**note:** this prints the key value when
   passed via CLI flag — §7.3). Sync exit 2 (Xcode running) → note printed,
   add_model exits 0 (the config *was* saved); any other non-zero → warn,
   add_model exits 1.

### 5.3 Exit codes

| Code | Meaning |
|---|---|
| 0 | success — including `No changes.`; also when `--sync` hits the Xcode-running guard (config saved, sync deferred) |
| 1 | error (bad/missing config, strict-JSON refusal, missing provider, missing required auth key, sync failure) |

## 6. Portability requirements (both scripts)

- No machine names, IPs, or project-specific identifiers in code, help text,
  or examples (use `myserver`, `http://server.com:1234/v1`).
- All paths overridable via flags. Config discovery consults the invoking
  cwd first (`./.opencode/opencode.json`), then the script location (§2);
  all other defaults resolve relative to the script location or the user's
  home.
- Python standard library only.
- Single auth key name: `LMSTUDIO_AUTH_KEY`. No legacy/alternate key names.
- Works against any OpenAI-compatible `/v1` server; LM Studio's private API
  is always an optional enhancement, never a requirement.

## 7. Integration contract for an Xcode extension

### 7.1 Invocation

```
Process / subprocess:
  [python3, <abs path to script>, <flags...>]
```

- Resolve the scripts from the project's `.opencode/scripts/` (or bundle copies).
- The scripts consult the invoking cwd only for config discovery (§2); no
  environment is required for basic operation. Non-interactive callers
  should pass `--config` explicitly.
- Capture stdout+stderr and surface it in a log view; it is safe to display
  verbatim except for the `running: <cmd>` line when a CLI key is in use (§7.3).

### 7.2 What an extension may rely on

1. **Exit codes are the control-flow API** (§4.5, §5.3). Do not parse stdout
   to decide success/failure.
2. **Idempotency:** re-running either script is always safe; `--dry-run` is a
   pure preview.
3. **`--acp-dir`** scopes sync to a scratch store — use it for all tests and
   for "preview the store diff" features; never test against the real store
   while Xcode's state is uncertain.
4. **`--config`** scopes config edits — the same discipline for
   `add_model.py`.
5. **Recovery:** every mutating run leaves a timestamped backup
   (3.3); the extension can offer "restore last backup" from those artifacts.
6. **Ordering for the add-model flow:** `--list-models` (read-only) →
   `add_model.py --dry-run` (show the diff to the user) →
   `add_model.py … --sync` (apply). `--sync` makes the model selectable in
   Xcode (auto-creating the agent when `--agent` is omitted).
7. **Xcode-running handling:** on sync exit 2, prompt the user to quit Xcode
   and re-run; the scripts never write while Xcode runs (unless `--force`,
   which the extension should not use by default).

### 7.3 Key handling and security

- The key is passed as `--LMSTUDIO_AUTH_KEY <key>` or via the
  `$LMSTUDIO_AUTH_KEY` environment variable, and is stored only in the
  registration plists' `environment` (plaintext under
  `~/Library/Developer/Xcode/` — inherent to Xcode's ACP design).
- **Prefer the environment variable** when the extension logs command lines:
  the `running: <cmd>` line prints the full key when it was passed as a CLI
  flag.
- Neither script writes the key into `opencode.json`, and neither prints it
  on its own (only the forwarded `running:` line, as above).
- The scripts never transmit the key to third parties; the only network calls
  are `GET …/v1/models` and (LM Studio only) `GET …/api/v1/models` to the
  provider's own `baseURL`.

### 7.4 Concurrency

- Two sync processes must not run concurrently (backup is a full copy; plist
  writes are not transactional across runs). Serialize in the extension.
- Xcode itself may rewrite the store while running — hence the exit-2 guard;
  the extension should not attempt `--force` on the user's behalf.

### 7.5 Suggested extension surfaces

| Surface | Mapping |
|---|---|
| "Add a model" command | `--list-models` (pick from variants) → `add_model.py --dry-run` (show diff) → apply with `--sync` |
| "Sync to Xcode" command | `sync_xcode_agents.py --dry-run` → apply; show the plan lines |
| "Remove stale agents" | `sync_xcode_agents.py --prune` (after showing the stale section) |
| "Reset" | restore from the latest `ACP-backup-*` / `opencode.json.bak-*` |

## 8. Known limitations / non-goals

- The ACP store is an **internal, undocumented** Xcode location. Apple may
  move or reformat it; both scripts would then fail loudly (missing dir /
  plist mismatch) rather than corrupt data. No warranty of any kind.
- No multi-machine or networked stores; one store per user per Mac.
- `--list-models` enrichment is LM-Studio-specific; other servers get the
  plain table.
- The private API's per-variant *installed* state is not distinguishable from
  *available*; the `*` marks the **selected** variant.
- Not affiliated with Apple or the OpenCode project.

## 9. Verification (what "tested" means for changes to these scripts)

1. `python3 -c "import ast; ast.parse(open(<script>).read())"` on both.
2. `--help` on both renders.
3. `sync --dry-run` against the real store is sane (base matched, no
   duplicate base, token source labeled).
4. Full mutation paths exercised against **scratch targets only**:
   `--config <tmp>/opencode.json --acp-dir <tmp>/ACP` (and `--acp-dir`
   forwarded through `add_model.py --sync`).
5. Idempotency: re-run → `No changes.` / `Nothing to do.`, zero new files.
6. Fallback: a minimal local HTTP server answering only `GET /v1/models`
   (OpenAI shape) must yield the plain `--list-models` table and default
   names/limits from the key segment.
7. `grep -riE 'machine-name|IP'` over the scripts returns nothing.
8. Config discovery: from a project with `.opencode/opencode.json` and no
   `--config` → found; from a directory without one → non-TTY dies 1
   listing the paths tried, TTY offers to create the default (`y` creates
   it; `--dry-run` never creates); `--config` overrides; the
   `<script dir>/../opencode.json` fallback still works from subdirectories.
