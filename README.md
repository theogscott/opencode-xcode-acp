# opencode-xcode-acp

Manage [OpenCode](https://opencode.ai) agents in **Xcode 26**'s coding
assistant from the terminal: register per-agent ACP external agents, and add
models/providers to your OpenCode config — all from two scripts, no GUI
fiddling.

Two Python 3 files. Standard library only — no pip install.

## Why this exists

Xcode 26's coding assistant can run external agents over
[ACP](https://agentclientprotocol.com/) (Agent Client Protocol), and OpenCode
ships an ACP entry point (`opencode acp`). Three gaps make doing this by hand
a pain:

1. **No registration API.** Neither `xcrun` nor any other public CLI exposes
   agent registration; registrations live as plists in
   `~/Library/Developer/Xcode/CodingAssistant/ACP/`. `sync_xcode_agents.py`
   maintains that store directly.
2. **No model picker.** This Xcode build renders no model selector for ACP
   agents — the agent *is* the model. The only per-conversation lever is the
   registration's **Environment Variables**, so the tool creates one
   registration per OpenCode agent.
3. **Project config wins.** `OPENCODE_CONFIG` (global config) has lower
   precedence than the project's `.opencode/opencode.json`, so you can't
   switch agents by pointing registrations at different global configs.
   Instead the project config contains
   `"default_agent": "{env:OPENCODE_AGENT}"`, and each registration sets
   `OPENCODE_AGENT` to its agent id — which is the working lever.

Authenticated servers additionally need their API key in the spawned process
environment, which the registration's `LMSTUDIO_AUTH_KEY` variable provides.

## What each script does

### `sync_xcode_agents.py` — config → Xcode store

Reads the `agents` section of `.opencode/opencode.json` and upserts one ACP
registration per agent into Xcode's store. Each registration is:

- `agent`: path to the opencode binary (default `/opt/homebrew/bin/opencode`)
- `arguments`: `["acp"]`
- `name`: display name
- `environment`: `OPENCODE_AGENT: <id>` plus `LMSTUDIO_AUTH_KEY: <token>`
  where the agent's provider is authenticated

How it behaves:

- **Stable UUIDs.** Matched registrations (by `OPENCODE_AGENT` value, or the
  one entry without it for the base) are updated in place; display names you
  renamed in Xcode's UI are preserved by default. `--overwrite` rewrites name,
  agent path, arguments, and environment.
- **One base entry** (no `OPENCODE_AGENT`) keeps the configured default model
  available.
- **Token resolution:** `--LMSTUDIO_AUTH_KEY <key>` → `$LMSTUDIO_AUTH_KEY` in
  your shell → a key already present in the store. The key never ends up in
  `opencode.json`.
- **Safety:** a timestamped backup of the whole ACP directory is written
  before the first change; refuses to run while Xcode is running
  (`--force` overrides); `--dry-run` prints a unified diff of the planned
  plist changes; `--prune` removes OpenCode registrations no longer in the
  config; only registrations whose command is the OpenCode binary are ever
  touched. `--config`, `--acp-dir`, `--agent`, `--no-backup` for
  non-default setups.

### `add_model.py` — terminal → opencode.json

Adds or updates a model under a provider in `.opencode/opencode.json`,
optionally creating the provider and/or an agent pinned to it:

- **Surgical diffs.** Unchanged values are re-serialized from the original
  file's text, so `--dry-run` output shows only what actually changes.
- Strict JSON only (`.jsonc` is refused so comments are never silently
  stripped); atomic write (temp + rename) with a timestamped
  `.bak-<timestamp>` alongside the file.
- **Keys are never written to the config.** `--LMSTUDIO_AUTH_KEY` is used for
  `--list-models` and forwarded to sync on `--sync`; if a provider needs a
  key and none is available, the script exits with an explicit error instead
  of writing a broken config.
- New providers are OpenAI-compatible (`package:
  @opencode/ai/providers/openai-compatible`): LM Studio, vLLM, or any server
  exposing `/v1`. `--baseURL` defaults to `http://127.0.0.1:1234/v1`;
  `--env ""` creates a keyless provider.
- Built-in provider IDs (e.g. `lmstudio`) are protected without `--force` —
  but `--create-provider` on an absent built-in creates a **models-only
  extension block** (no `package`/`baseURL`/`env`), keeping the built-in's
  auth and settings; `--force` is for deliberately overriding/shadowing one.
- `--sync` runs `sync_xcode_agents.py` afterwards (forwarding the key and
  `--acp-dir`), so *add model + create agent + register in Xcode* is one
  command.
- `--make-default` makes the model added/updated by the command the root
  `model` — the default when no agent is selected (no `OPENCODE_AGENT`);
  `--default-to KEY` switches the default to an existing model key. Both
  leave the `{env:OPENCODE_AGENT}` mechanism intact.
- `--list-models` (LM Studio) lists every quant variant as a full modelID
  with `[mlx]`/`[gguf]` format tags — per variant for mixed-format models.

## Requirements

- macOS with Xcode 26 (external agent / ACP support)
- [OpenCode](https://opencode.ai) installed
- Python 3.9+ (standard library only)
- A project with `.opencode/opencode.json` (the scripts offer to create a
  default one if it's missing)
- For remote models: LM Studio or any OpenAI-compatible server

## Quick start

```sh
# 1. In .opencode/opencode.json, map the registration's env var to an agent:
#      "default_agent": "{env:OPENCODE_AGENT}"
#    and for each authenticated provider:
#      "env": ["LMSTUDIO_AUTH_KEY"]

# 2. Register all configured agents in Xcode (quit Xcode first):
python3 .opencode/scripts/sync_xcode_agents.py --dry-run   # preview
python3 .opencode/scripts/sync_xcode_agents.py

# 3. Add a new model + agent and register it in Xcode — one command:
python3 .opencode/scripts/add_model.py --provider myserver --create-provider \
    --baseURL http://server.com:1234/v1 \
    --modelID "meta/llama-40b" --name "Llama 40B (myserver)" \
    --context 32768 --output 8192 --agent myserver \
    --LMSTUDIO_AUTH_KEY <key> --sync

# 4. See what a server offers (to pick a modelID):
python3 .opencode/scripts/add_model.py --provider myserver --list-models
```

In Xcode, the New Conversation agent pop-up now lists every registration;
picking one selects that agent's model.

<img width="1500" height="1201" alt="CleanShot 2026-12-05 at 16 11 16" src="https://github.com/user-attachments/assets/89bc16ec-7fa2-4ca4-9235-c3ae34840a35" />

<img width="688" height="446" alt="CleanShot 2026-12-05 at 16 12 32" src="https://github.com/user-attachments/assets/8c6622b6-8d72-498e-b633-12441fd144dc" />

<img width="995" height="370" alt="CleanShot 2026-12-05 at 16 08 22" src="https://github.com/user-attachments/assets/6c39917a-34bc-4e6b-9f5c-906238e04813" />




## Use at your own risk

- Xcode's external agent store is an **internal, undocumented** location;
  there is no public API for agent registration. Apple may move, rename, or
  remove it in any future Xcode update.
- The scripts write plists under `~/Library/Developer/Xcode/`. A timestamped
  backup is created before changes, but there is **no warranty of any kind**
  — use at your own risk.
- This project is not affiliated with Apple or the OpenCode project.

## License

[MIT](LICENSE)
