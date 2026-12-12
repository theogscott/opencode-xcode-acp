#!/usr/bin/env python3
"""
add_model.py — add (or update) an LLM model in an OpenCode config file.

Optionally creates the provider, creates an agent pinned to the model,
sets the default agent, and registers everything in Xcode's external-agent
store by invoking sync_xcode_agents.py.

Companion to sync_xcode_agents.py (same directory, same conventions:
config discovery — --config, then ./.opencode/opencode.json, then
<script dir>/../opencode.json, with an interactive offer to create a
default if none is found; 2-space-indent JSON, timestamped backups,
dry-run before apply).

The LM Studio auth key (--LMSTUDIO_AUTH_KEY) is NEVER written into the
config: provider "env" fields only name the variable. The key value is
used to (a) authenticate --list-models requests and (b) forwarded to
sync_xcode_agents.py when --sync is used.

Notes
-----
- Provider IDs share a namespace with opencode's built-in providers.
  Overriding a built-in ID (e.g. lmstudio) or an existing provider
  requires --force.
- The config file must be strict JSON (no comments); .jsonc files are
  refused so comments are never silently stripped.
- The file is written atomically (temp + rename) with a timestamped
  backup alongside it.
- A new provider that points at the LOCAL LM Studio (127.0.0.1:1234)
  needs its own auth env var: the built-in "lmstudio" provider uses the
  credential saved in opencode's auth store, which generic providers
  cannot read. All authenticated providers use the single LMSTUDIO_AUTH_KEY
  variable; local LM Studio is served by the built-in provider, which
  needs no key at all.

Usage (from the project root)
-----------------------------
    # add a model to an existing provider
    python3 .opencode/scripts/add_model.py --provider lmstudio \
        --modelID "qwen/qwen3.8-27b@8bit" --name "Qwen3.8 27B (8-bit)" \
        --context 262144 --output 32768 --tools

    # create a new provider + model + agent, then register it in Xcode
    python3 .opencode/scripts/add_model.py --provider myserver --create-provider \
        --baseURL http://server.com:1234/v1 \
        --modelID "meta/llama-40b" --name "Llama 40B (myserver)" \
        --context 32768 --output 8192 --agent myserver --agent-desc "..." \
        --LMSTUDIO_AUTH_KEY <key> --sync

    # see what a server offers (pick a modelID)
    python3 .opencode/scripts/add_model.py --provider myserver --list-models

    # switch the default model to an existing config key (standalone)
    python3 .opencode/scripts/add_model.py --provider lmstudio --default-to flint8

    python3 .opencode/scripts/add_model.py --help
"""

import argparse
import difflib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from copy import deepcopy
from pathlib import Path

DEFAULT_PACKAGE = "@opencode/ai/providers/openai-compatible"
DEFAULT_BASE_URL = "http://127.0.0.1:1234/v1"
KEY_NAME = "LMSTUDIO_AUTH_KEY"
BUILTIN_PROVIDER_IDS = {"lmstudio"}
SYNC_SCRIPT = Path(__file__).resolve().parent / "sync_xcode_agents.py"

# Minimal bootstrap config offered when no opencode.json is found (project
# config location per https://opencode.ai/docs/config/). The default_agent
# placeholder is what makes OPENCODE_AGENT registrations select the session's
# agent — without it, registrations launch but fall back to the built-in agent.
DEFAULT_CONFIG_TEMPLATE = """{
  "$schema": "https://opencode.ai/config.json",
  "default_agent": "{env:OPENCODE_AGENT}"
}
"""


def warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def resolve_config_path(cli_path, dry_run: bool = False) -> Path:
    """Find the config to use, first hit wins:
      1. --config PATH (explicit)
      2. ./.opencode/opencode.json (the project you are running in)
      3. <script dir>/../opencode.json (the .opencode/scripts/ layout)
    If none exists, offer to create a default in the current project
    (interactive sessions only; --dry-run and non-TTY die with instructions)."""
    if cli_path:
        p = Path(cli_path).expanduser().resolve()
        if not p.is_file():
            die(f"config not found: {p}")
        return p
    candidates = [
        Path.cwd() / ".opencode" / "opencode.json",
        Path(__file__).resolve().parent.parent / "opencode.json",
    ]
    for p in candidates:
        if p.is_file():
            return p.resolve()
    looked = "config not found (looked in):\n" + "\n".join(f"  - {p}" for p in candidates)
    target = candidates[0]
    howto = ("create it (or pass --config PATH), e.g.:\n"
             + DEFAULT_CONFIG_TEMPLATE.rstrip())
    if dry_run:
        die(f"{looked}\n--dry-run writes nothing; {howto}")
    if not sys.stdin.isatty():
        die(f"{looked}\nnon-interactive session; {howto}")
    print(looked)
    try:
        answer = input(f"Create {target} with this default config? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer.strip().lower() not in ("y", "yes"):
        die(f"no config; {howto}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(DEFAULT_CONFIG_TEMPLATE)
    print(f"created: {target}")
    me = Path(__file__).resolve()
    print(
        "\nNext steps (from this project):\n"
        "  1. list what the server offers (to pick a modelID):\n"
        f"       python3 {me} --provider myserver --baseURL http://server.com:1234/v1 --list-models\n"
        "  2. create the provider + model + agent:\n"
        f"       python3 {me} --provider myserver --create-provider --baseURL http://server.com:1234/v1 \\\n"
        '           --modelID "meta/llama-40b" --name "Llama 40B (myserver)" --agent myserver'
    )
    return target.resolve()


def load_config(config_path: Path):
    """Load strict JSON only (refuse .jsonc so comments are never lost)."""
    raw = config_path.read_text()
    try:
        return raw, json.loads(raw)
    except json.JSONDecodeError as e:
        die(f"refusing to edit {config_path}: not strict JSON ({e}) — "
            "comments would be lost; convert to .json first")


def resolve_base_url(config: dict, provider: str, explicit: str) -> str:
    prov = (config.get("providers") or {}).get(provider)
    if isinstance(prov, dict):
        bu = (prov.get("settings") or {}).get("baseURL")
        if isinstance(bu, str) and bu:
            return bu
    return explicit


def lmstudio_models(base_url: str, key):
    """Best-effort fetch of LM Studio's private model API, which reports every
    quant variant (full modelIDs) plus context and capabilities. Returns the
    models list, or None on non-LM-Studio servers / any failure."""
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    url = root + "/api/v1/models"
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return None
    models = data.get("models") if isinstance(data, dict) else None
    return models if isinstance(models, list) else None


def infer_format(variant_id: str):
    """Best-effort GGUF/MLX classification from a variant's quant suffix.
    LM Studio naming: llama.cpp quant names (q4_k_m, q8_0, iq3_m) are GGUF;
    bit-depth / float formats (4bit, 6bit, mxfp4, nvfp4) are MLX. Returns
    'gguf', 'mlx', or None when the suffix matches no known pattern. The API
    reports format per model only (mirroring the selected variant), so
    mixed-format models must be classified per variant this way."""
    if "@" not in variant_id:
        return None
    suffix = variant_id.rsplit("@", 1)[-1].lower()
    if not suffix:
        return None
    if re.match(r"^i?q\d", suffix):
        return "gguf"
    if (re.match(r"^\d+bit$", suffix) or re.match(r"^(mx)?fp\d+$", suffix)
            or re.match(r"^nvfp\d+$", suffix)):
        return "mlx"
    return None


def print_enriched(rows, lm_models) -> bool:
    """Print one block per model listing its full quant-variant modelIDs.
    Standard rows match LM entries by key, or by base key when the row is a
    suffixed variant id (e.g. 'qwen/x@8bit' -> 'qwen/x'). Returns False only
    when NO row matched, so the caller falls back to the plain table; rows the
    private API doesn't cover (e.g. LM Studio draft models, which have no
    variant entry) are printed afterwards as plain leftovers."""
    by_key = {}
    for m in lm_models:
        if isinstance(m, dict) and m.get("key"):
            by_key[str(m["key"])] = m
    covered = set()
    leftovers = []
    for row in rows:
        mid = row[0]
        m = by_key.get(mid) or by_key.get(mid.split("@")[0])
        if m is None:
            leftovers.append(row)
        else:
            covered.add(m["key"])
    if not covered:
        return False
    print("(* = selected variant — each variant line is a full modelID for --modelID)")
    for key in sorted(covered):
        m = by_key[key]
        name = display_label(m)
        variants = [str(v) for v in (m.get("variants") or [])]
        sel = m.get("selected_variant")
        if not variants:
            variants = [str(sel)] if sel else [str(m["key"])]
        # The API's format mirrors the selected variant; when the variants
        # span formats (inferred from quant suffixes), tag the variant lines
        # instead of the header to avoid mislabeling the model.
        inferred = {infer_format(v) for v in variants}
        inferred.discard(None)
        mixed = len(inferred) > 1
        extra = []
        fmt = m.get("format")
        if not mixed and isinstance(fmt, str) and fmt:
            extra.append(f"[{fmt}]")
        if m.get("max_context_length") is not None:
            extra.append(f"ctx={m['max_context_length']}")
        caps = m.get("capabilities") or {}
        if caps.get("trained_for_tool_use"):
            extra.append("tools")
        if caps.get("vision"):
            extra.append("vision")
        head = f"{name or m['key']}  ({m['key']})"
        if extra:
            head += "   " + "  ".join(extra)
        print(head)
        for v in variants:
            tag = ""
            if mixed:
                vfmt = infer_format(v)
                if vfmt:
                    tag = f"  [{vfmt}]"
            print(f"  {v}{'  *' if v == sel else ''}{tag}")
    if leftovers:
        w = max(len(r[0]) for r in leftovers)
        print(f"\n(no variant info from the LM Studio API for {len(leftovers)} model(s))")
        print(f"{'modelID':<{w}}  max_context  name")
        for mid, mc, name in leftovers:
            print(f"{mid:<{w}}  {str(mc) if mc is not None else '?':<12}  {name}")
    return True


def display_label(m) -> str:
    """'Display name + params' for a private-API model entry, de-duplicated."""
    name = str(m.get("display_name") or "")
    ps = str(m.get("params_string") or "")
    if ps and ps not in name:
        name = f"{name} {ps}".strip()
    return name


def model_info(base_url: str, key, model_id: str):
    """Best-effort lookup of one model via the LM Studio private API.
    Returns (name, max_context): a display name (with the quant suffix when
    the model has several variants) and the reported context length, or
    (None, None) when the server doesn't offer the info."""
    models = lmstudio_models(base_url, key)
    if not models:
        return None, None
    for m in models:
        if not isinstance(m, dict):
            continue
        variants = [str(v) for v in (m.get("variants") or [])]
        if model_id not in variants and model_id != m.get("key"):
            continue
        name = display_label(m)
        if len(variants) > 1 and "@" in model_id:
            name = f"{name} ({model_id.split('@')[-1]})"
        return (name or None), m.get("max_context_length")
    return None, None


def list_models(base_url: str, key, provider: str) -> None:
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(url)
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            extra = ""
            if "127.0.0.1:1234" in base_url or "localhost:1234" in base_url:
                extra = (" (local LM Studio: the built-in provider uses the token saved in "
                         "~/.local/share/opencode/auth.json under 'lmstudio', which generic "
                         "providers cannot read — pass the same token via --LMSTUDIO_AUTH_KEY)")
            die(f"401 from {url} — server requires auth; pass --LMSTUDIO_AUTH_KEY <key>{extra}")
        die(f"HTTP {e.code} from {url}: {e.reason}")
    except Exception as e:
        die(f"cannot reach {url}: {e}")
    rows = []
    for m in data.get("data", []):
        if not isinstance(m, dict):
            continue
        rows.append((str(m.get("id", "?")), m.get("max_context"), str(m.get("name", "") or "")))
    rows.sort()
    if not rows:
        print(f"(no models reported by {url})")
        return
    lm = lmstudio_models(base_url, key)
    if lm and print_enriched(rows, lm):
        return
    w = max(len(r[0]) for r in rows)
    print(f"{'modelID':<{w}}  max_context  name")
    for mid, mc, name in rows:
        mc_s = str(mc) if mc is not None else "?"
        print(f"{mid:<{w}}  {mc_s:<12}  {name}")
    print(f"\n({len(rows)} models on {provider} — use the modelID with --modelID)")


def split_obj(obj_text: str):
    """Split JSON object text into (key, value, value_text) items."""
    dec = json.JSONDecoder()
    items = []
    i = obj_text.index("{") + 1
    n = len(obj_text)
    while True:
        while i < n and obj_text[i] in " \t\r\n,":
            i += 1
        if i >= n or obj_text[i] == "}":
            break
        key, i = dec.raw_decode(obj_text, i)
        while i < n and obj_text[i] in " \t\r\n":
            i += 1
        i += 1  # colon
        while i < n and obj_text[i] in " \t\r\n":
            i += 1
        _val, end = dec.raw_decode(obj_text, i)
        items.append((key, obj_text[i:end]))
        i = end
    return items


def first_key_indent(text: str) -> int:
    m = re.search(r"\n( +)\"", text)
    return len(m.group(1)) if m else 0


def render_json(obj, old_text: str, old_obj, level: int) -> str:
    """Render obj as indented JSON text.

    level = 2-space indent level of obj's keys (top level of a file = 1).
    Unchanged values are reused verbatim from old_text (recursively for
    dicts) so diffs stay surgical and the file's own formatting is
    preserved. Reuse only applies when old_text is a well-indented object
    whose keys sit at exactly this level; anything else is re-serialized.
    """
    if not isinstance(obj, dict):
        return json.dumps(obj)
    old_items = {}
    if isinstance(old_obj, dict) and first_key_indent(old_text) == 2 * level:
        try:
            old_items = {k: vt for k, vt in split_obj(old_text)}
        except Exception:
            old_items = {}
    brace = "  " * (level - 1)
    entries = []
    for k, v in obj.items():
        old_vt = old_items.get(k)
        old_v = old_obj.get(k) if isinstance(old_obj, dict) else None
        if old_vt is not None and v == old_v:
            # Unchanged value: reuse the original text (scalars, lists, dicts).
            lines = old_vt.split("\n")
        elif isinstance(v, dict):
            lines = render_json(
                v, old_vt if isinstance(old_v, dict) else "", old_v, level + 1
            ).split("\n")
            lines[0] = lines[0].lstrip(" ")  # brace inlines after "key: "
        elif isinstance(v, list):
            lines = json.dumps(v, indent=2).split("\n")
            lines = lines[0:1] + [("  " * level + l) if l else l for l in lines[1:]]
        else:
            lines = [json.dumps(v)]
        entries.append([f"{brace}  {json.dumps(k)}: {lines[0]}"] + lines[1:])
    out = [brace + "{"]
    for i, entry in enumerate(entries):
        if i < len(entries) - 1:
            entry = entry[:-1] + [entry[-1] + ","]  # comma on the value's last line
        out.extend(entry)
    out.append(brace + "}")
    return "\n".join(out)


def require_key(auth_key, env_var, extra_vars, what: str) -> str:
    """The auth key must be available: --LMSTUDIO_AUTH_KEY, the provider's own
    env var, or $LMSTUDIO_AUTH_KEY. Otherwise exit with a clear error."""
    key = auth_key
    if not key and env_var:
        key = os.environ.get(env_var)
    if not key:
        for v in extra_vars or []:
            key = os.environ.get(v)
            if key:
                break
    if not key:
        key = os.environ.get(KEY_NAME)
    if not key:
        src = f" or export ${env_var}" if env_var else ""
        die(f"an auth key is required for {what}: pass --LMSTUDIO_AUTH_KEY <key>{src}")
    return key


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Add (or update) an LLM model in an OpenCode config, "
                    "optionally creating the provider, an agent, and the Xcode registration.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  python3 .opencode/scripts/add_model.py --provider lmstudio \\\n"
               '      --modelID "qwen/qwen3.8-27b@8bit" --name "Qwen3.8 27B (8-bit)" \\\n'
               "      --context 262144 --output 32768 --tools\n"
               "  python3 .opencode/scripts/add_model.py --provider myserver --create-provider \\\n"
               "      --baseURL http://server.com:1234/v1 \\\n"
               '      --modelID "meta/llama-40b" --name "Llama 40B (myserver)" \\\n'
               "      --context 32768 --output 8192 --agent myserver --LMSTUDIO_AUTH_KEY <key> --sync\n"
               "  python3 .opencode/scripts/add_model.py --provider myserver --list-models\n",
    )
    ap.add_argument("--config", default=None, metavar="PATH",
                    help="config file to edit (default: ./.opencode/opencode.json, then "
                         "<script dir>/../opencode.json; offers to create a default if missing)")
    ap.add_argument("--provider", metavar="ID", required=True,
                    help="provider ID the model is added under (e.g. lmstudio, or a custom provider ID)")
    ap.add_argument("--create-provider", nargs="?", const="", default=None, metavar="ID",
                    help="create the provider if it does not exist "
                         "(ID defaults to --provider; requires --force if it already exists "
                         "or is a built-in ID)")
    ap.add_argument("--baseURL", dest="base_url", default=DEFAULT_BASE_URL, metavar="URL",
                    help="base URL for a new provider (default: %(default)s)")
    ap.add_argument("--package", default=DEFAULT_PACKAGE, metavar="PKG",
                    help="provider package for a new provider (default: %(default)s)")
    ap.add_argument("--env", metavar="VAR", default=KEY_NAME,
                    help="auth env var name for a new provider (default: %(default)s; "
                         'pass "" to omit for keyless servers)')
    ap.add_argument("--provider-name", metavar="NAME",
                    help="display name for a new provider (optional)")
    ap.add_argument("--modelID", dest="model_id", default=None, metavar="MODELID",
                    help="model identifier sent to the provider "
                         "(e.g. qwen/qwen3.8-27b@8bit, qwen/qwen3.5-9b); "
                         "not needed for --list-models or --default-to")
    ap.add_argument("--key", metavar="KEY",
                    help="config key for the model (default: last segment of --modelID)")
    ap.add_argument("--name", metavar="NAME",
                    help="display name (default: the model's name from the server, else the key)")
    ap.add_argument("--context", type=int, metavar="N",
                    help="context limit; omit to use what the model reports")
    ap.add_argument("--output", type=int, metavar="N",
                    help="output limit; omit to use what the model reports")
    ap.add_argument("--tools", action="store_true", help="mark the model as tool-capable")
    ap.add_argument("--vision", action="store_true", help="mark the model as vision-capable")
    ap.add_argument("--agent", metavar="ID",
                    help="also create/update an agent pinned to this model "
                         "(with --sync, defaults to the model key)")
    ap.add_argument("--agent-desc", metavar="TEXT", help="agent description (default: the model name)")
    ap.add_argument("--agent-mode", default="all", metavar="MODE",
                    help="agent mode (default: %(default)s)")
    ap.add_argument("--agent-system", metavar="TEXT", help="agent system prompt")
    ap.add_argument("--default-agent", metavar="ID",
                    help="set the root default_agent to this agent")
    ap.add_argument("--make-default", action="store_true",
                    help="make the model added/updated by this command the root default "
                         'model (sets "model": "<provider>/<key>")')
    ap.add_argument("--default-to", metavar="KEY", default=None,
                    help="standalone: set the root default model to an existing config "
                         'key (sets "model": "<provider>/KEY"); --modelID not needed')
    ap.add_argument("--" + KEY_NAME, dest="auth_key", metavar="KEY", default=None,
                    help=f"LM Studio auth key value: used for --list-models and forwarded to "
                         f"sync on --sync (never written into the config)")
    ap.add_argument("--list-models", action="store_true",
                    help="list models the provider's server offers (LM Studio: with full "
                         "quant variants), then exit")
    ap.add_argument("--dry-run", action="store_true", help="print a diff of the config, write nothing")
    ap.add_argument("--no-backup", action="store_true", help="skip the timestamped backup")
    ap.add_argument("--force", action="store_true",
                    help="allow overriding a built-in provider ID or an existing provider's settings")
    ap.add_argument("--sync", action="store_true",
                    help="run sync_xcode_agents.py to register agents in Xcode "
                         "(also when the config is unchanged; --dry-run applies to it too)")
    ap.add_argument("--acp-dir", default=None, metavar="PATH",
                    help="ACP registration directory, forwarded to sync_xcode_agents.py "
                         "(default: its own; mainly for testing against a scratch store)")
    args = ap.parse_args()

    if args.make_default and args.default_to:
        die("--make-default and --default-to are mutually exclusive")
    if args.default_to and (args.agent or args.default_agent):
        die("--default-to is a standalone default switch; it cannot be combined "
            "with --agent or --default-agent")

    # Resolve the create-provider ID.
    create_id = None
    if args.create_provider is not None:
        create_id = args.create_provider if args.create_provider else args.provider
        if args.provider != create_id:
            die(f"--provider ({args.provider}) and --create-provider ({create_id}) disagree")

    config_path = resolve_config_path(args.config, dry_run=args.dry_run)
    raw, config = load_config(config_path)
    original = deepcopy(config)

    # --list-models: read-only, exit after.
    if args.list_models:
        base = resolve_base_url(config, args.provider, args.base_url)
        prov = (config.get("providers") or {}).get(args.provider)
        prov_env = prov.get("env") if isinstance(prov, dict) else None
        if prov_env:
            key = require_key(args.auth_key, None, prov_env, f"listing models on '{args.provider}'")
        else:
            key = args.auth_key or os.environ.get(KEY_NAME)
        list_models(base, key, args.provider)
        return

    if not args.model_id and not args.default_to:
        die("--modelID is required (unless --list-models or --default-to)")

    # --- provider ---
    providers = config.setdefault("providers", {})
    provider = providers.get(args.provider)
    if create_id:
        builtin = args.provider in BUILTIN_PROVIDER_IDS
        if builtin and not args.force and provider is None:
            # Built-in id absent from the config: create a minimal models-only
            # extension block. OpenCode merges config models into the built-in
            # provider, keeping its auth store and model discovery — no
            # package/baseURL/env is written, and those flags don't apply.
            provider = {"models": {}}
            providers[args.provider] = provider
            print(f"note: '{args.provider}' is a built-in provider — added a "
                  f"models-only block (built-in settings/auth kept; "
                  f"package/baseURL/env flags ignored)")
        elif builtin and not args.force:
            die(f"'{args.provider}' is a built-in provider ID; pass --force to override its settings")
        elif provider is not None and not args.force:
            die(f"provider '{args.provider}' already exists; pass --force to update its provider-level settings")
        else:
            if args.env:
                require_key(args.auth_key, args.env, None, f"creating provider '{args.provider}'")
            if not isinstance(provider, dict):
                provider = {}
            if args.provider_name:
                provider["name"] = args.provider_name
            provider["package"] = args.package
            provider.setdefault("settings", {})["baseURL"] = args.base_url
            if args.env:
                provider["env"] = [args.env]
            providers[args.provider] = provider
    if provider is None:
        die(f"provider '{args.provider}' does not exist in {config_path}; "
            f"pass --create-provider to create it")
    if not isinstance(provider, dict):
        die(f"provider '{args.provider}' in the config is malformed (not an object)")

    default_set = None
    if args.default_to:
        # Standalone pure default switch: point the root "model" at an existing
        # config key. The models block and the agent sections are not touched.
        existing = provider.get("models")
        existing = existing if isinstance(existing, dict) else {}
        if args.default_to not in existing:
            avail = ", ".join(sorted(existing)) or "(none)"
            die(f"no model '{args.default_to}' under provider '{args.provider}' "
                f"in {config_path}; available keys: {avail}")
        config["model"] = f"{args.provider}/{args.default_to}"
        default_set = f"{args.provider}/{args.default_to}"
    else:
        # --- server-reported defaults (best-effort; silent fallback) ---
        info_name, info_context = None, None
        if args.name is None or args.context is None:
            base = resolve_base_url(config, args.provider, args.base_url)
            prov_env = provider.get("env")
            lookup_key = args.auth_key or os.environ.get(KEY_NAME)
            if not lookup_key and prov_env:
                lookup_key = os.environ.get(prov_env[0])
            info_name, info_context = model_info(base, lookup_key, args.model_id)

        # --- model ---
        model_key = args.key or args.model_id.split("/")[-1]
        model_name = args.name or info_name or model_key
        entry = {"name": model_name, "modelID": args.model_id}
        limit = {}
        if args.context is not None:
            limit["context"] = args.context
        elif info_context is not None:
            limit["context"] = info_context
        if args.output is not None:
            limit["output"] = args.output
        if limit:
            entry["limit"] = limit
        if args.tools or args.vision:
            entry["capabilities"] = {
                "tools": bool(args.tools),
                "input": ["text", *(["image"] if args.vision else [])],
                "output": ["text"],
            }
        models = provider.setdefault("models", {})
        if model_key in models and models[model_key] != entry:
            print(f"note: replacing existing model '{args.provider}/{model_key}' "
                  f"(was: {json.dumps(models[model_key])})")
        models[model_key] = entry
        if args.make_default:
            config["model"] = f"{args.provider}/{model_key}"
            default_set = f"{args.provider}/{model_key}"

        # --- agent ---
        agent_id = args.agent
        if not agent_id and args.sync:
            agent_id = model_key
            if agent_id not in (config.get("agents") or {}):
                print(f"note: --sync without --agent — creating agent '{agent_id}' "
                      f"(pass --agent to choose a different ID)")
        if agent_id:
            agents = config.setdefault("agents", {})
            agent = agents.get(agent_id)
            agent = dict(agent) if isinstance(agent, dict) else {}
            agent["mode"] = args.agent_mode
            agent["model"] = f"{args.provider}/{model_key}"
            if args.agent_desc:
                agent["description"] = args.agent_desc
            elif "description" not in agent:
                agent["description"] = model_name
            if args.agent_system:
                agent["system"] = args.agent_system
            agents[agent_id] = agent

        # --- default agent ---
        if args.default_agent:
            cur = config.get("default_agent")
            if isinstance(cur, str) and "{env:" in cur:
                warn(f"root default_agent is the placeholder {cur!r}; replacing it "
                     f"with the literal '{args.default_agent}' — OPENCODE_AGENT will "
                     f"no longer select the agent (Xcode per-registration selection "
                     f"stops working)")
            config["default_agent"] = args.default_agent

    # --- report / apply ---
    if config == original:
        if not args.sync:
            print("No changes.")
            return
        print("No config changes.")
    else:
        new_text = render_json(config, raw, original, 1) + "\n"
        if args.dry_run:
            diff = difflib.unified_diff(
                raw.splitlines(), new_text.splitlines(),
                fromfile=str(config_path), tofile=str(config_path) + " (new)", lineterm="")
            lines = list(diff)
            if not lines:
                print("No changes.")
            else:
                print("\n".join(lines))
                print("(dry run — no changes written)")
            if not args.sync:
                return
        else:
            if not args.no_backup:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                backup = config_path.with_name(config_path.name + f".bak-{stamp}")
                backup.write_text(raw)
                print(f"backup: {backup}")

            mode = stat.S_IMODE(os.stat(config_path).st_mode)
            fd, tmp = tempfile.mkstemp(dir=str(config_path.parent),
                                       prefix=config_path.name + ".", suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as f:
                    f.write(new_text)
                os.chmod(tmp, mode)
                os.replace(tmp, config_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            print(f"updated: {config_path}")
            if default_set:
                print(f"set default model: {default_set}")

    if args.sync:
        if not SYNC_SCRIPT.is_file():
            die(f"sync script not found: {SYNC_SCRIPT}")
        cmd = [sys.executable, str(SYNC_SCRIPT), "--config", str(config_path)]
        if args.auth_key:
            cmd += ["--" + KEY_NAME, args.auth_key]
        if args.acp_dir:
            cmd += ["--acp-dir", args.acp_dir]
        if args.dry_run:
            cmd += ["--dry-run"]
        print(f"\nrunning: {' '.join(cmd)}")
        rc = subprocess.run(cmd).returncode
        if rc == 0:
            pass
        elif rc == 2:
            print("\nnote: Xcode is running — quit it and rerun sync_xcode_agents.py "
                  f"(config changes were saved to {config_path})")
        else:
            warn(f"sync failed (exit {rc}); the config was updated, but fix the issue and rerun "
                 f"sync_xcode_agents.py manually")
            sys.exit(1)


if __name__ == "__main__":
    main()
