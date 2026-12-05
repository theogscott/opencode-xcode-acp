#!/usr/bin/env python3
"""
sync_xcode_agents.py — sync OpenCode agent registrations into Xcode 26's
Coding Intelligence external-agent store.

Background
----------
Xcode has no CLI for registering external agents (verified: the xcrun
toolchain's only relevant binary is `mcpbridge` / `xcrun agent`, which is
the launcher Xcode uses to *start* agents; registration is handled by the
background com.apple.dt.ExternalModelService XPC service, which has no CLI).

Registrations live as one XML plist per agent in:

    ~/Library/Developer/Xcode/CodingAssistant/ACP/<UUID>.plist

Schema (Xcode 26, December 2026 — private, may change between releases):

    {
      "agent": "/opt/homebrew/bin/opencode",  # executable
      "arguments": ["acp"],                   # argv
      "environment": { "OPENCODE_AGENT": "flint8", ... },
      "name": "OpenCode – Flint 40B (8-bit)"  # display name
    }

This script walks the "agents" block of .opencode/opencode.json and upserts
one registration per agent. Each registration pins the agent via the
OPENCODE_AGENT environment variable, which the project config resolves
through "{env:OPENCODE_AGENT}" for default_agent — so picking the agent in
Xcode's New Conversation pop-up picks the model. One base "OpenCode"
registration (no OPENCODE_AGENT) is kept for the configured default.

The LM Studio auth token is passed as LMSTUDIO_AUTH_KEY. Any provider in
opencode.json that needs one should list it in its "env" field, e.g.
"env": ["LMSTUDIO_AUTH_KEY"]. Token source priority:
  1. --LMSTUDIO_AUTH_KEY <key>
  2. LMSTUDIO_AUTH_KEY in your shell environment
  3. an existing registration

Using in another project
------------------------
Copy this script to <project>/.opencode/scripts/ (it finds
.opencode/opencode.json relative to its own location, so no path setup
needed). Make sure that project's opencode.json maps the agent to the env
var — "default_agent": "{env:OPENCODE_AGENT}" — so the registration's
OPENCODE_AGENT value actually selects the session's agent. Otherwise the
entries still launch fine but sessions fall back to the configured
default agent.

Update behavior
---------------
Matched registrations (by OPENCODE_AGENT value, or by the base name) are
updated in place: same UUID, and by default the display name and any other
environment variables you set in the UI are preserved. Pass --overwrite to
rewrite everything: display name, agent path, arguments, and environment
(managed keys only).

Usage (from the project root)
-----------------------------
    python3 .opencode/scripts/sync_xcode_agents.py                 # apply
    python3 .opencode/scripts/sync_xcode_agents.py --dry-run       # preview
    python3 .opencode/scripts/sync_xcode_agents.py --prune         # apply + remove stale OpenCode registrations
    python3 .opencode/scripts/sync_xcode_agents.py --overwrite     # full rewrite of matched entries
    python3 .opencode/scripts/sync_xcode_agents.py --LMSTUDIO_AUTH_KEY <key>
    python3 .opencode/scripts/sync_xcode_agents.py --help

Quit Xcode before applying (it may overwrite the store while running).
A timestamped backup of the ACP directory is written to
~/Library/Developer/Xcode/CodingAssistant/ACP-backup-<timestamp>
before the first change.
"""

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

DEFAULT_AGENT_BIN = "/opt/homebrew/bin/opencode"
BASE_NAME = "OpenCode"
NAME_PREFIX = "OpenCode – "
KEY_NAME = "LMSTUDIO_AUTH_KEY"
ACP_ARG = "acp"


def warn(msg: str) -> None:
    print(f"  ! {msg}", file=sys.stderr)


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def default_acp_dir() -> Path:
    return Path.home() / "Library/Developer/Xcode/CodingAssistant/ACP"


def scan_entries(acp_dir: Path, agent_bin: str):
    """Return list of (uuid_str, data_dict, path, is_opencode_registration)."""
    entries = []
    for p in sorted(acp_dir.glob("*.plist")):
        try:
            with open(p, "rb") as f:
                data = plistlib.load(f)
        except Exception as e:
            warn(f"skipping unreadable {p.name}: {e}")
            continue
        if not isinstance(data, dict):
            continue
        binary = str(data.get("agent", ""))
        is_oc = binary == agent_bin or binary.rstrip("/").endswith("opencode")
        entries.append((p.stem, data, p, is_oc))
    return entries


def resolve_token(cli_key, entries):
    """Return (token, source) from cli > env > existing registrations."""
    if cli_key:
        return cli_key, "cli"
    if os.environ.get(KEY_NAME):
        return os.environ[KEY_NAME], "env"
    for _, data, _, _ in entries:
        env = data.get("environment")
        if isinstance(env, dict) and env.get(KEY_NAME):
            return str(env[KEY_NAME]), "store"
    return None, None


def model_display(config: dict, model_ref: str) -> str:
    """Resolve a 'provider/key' model ref to its configured display name."""
    if "/" not in model_ref:
        return model_ref
    provider, key = model_ref.split("/", 1)
    models = ((config.get("providers") or {}).get(provider) or {}).get("models") or {}
    info = models.get(key)
    if isinstance(info, dict) and info.get("name"):
        return str(info["name"])
    return key


def write_plist(path: Path, data: dict) -> None:
    with open(path, "wb") as f:
        plistlib.dump(data, f, fmt=plistlib.FMT_XML)


def xcode_running() -> bool:
    try:
        return subprocess.run(
            ["pgrep", "-x", "Xcode"], capture_output=True, text=True
        ).returncode == 0
    except FileNotFoundError:
        return False


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Sync OpenCode agent registrations into Xcode's external-agent store "
                    "(~/Library/Developer/Xcode/CodingAssistant/ACP).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  python3 .opencode/scripts/sync_xcode_agents.py --dry-run\n"
               "  python3 .opencode/scripts/sync_xcode_agents.py --prune\n"
               "  python3 .opencode/scripts/sync_xcode_agents.py --overwrite --LMSTUDIO_AUTH_KEY <key>\n"
               "  python3 .opencode/scripts/sync_xcode_agents.py --agent /opt/homebrew/bin/opencode\n",
    )
    ap.add_argument(
        "--config",
        default=str(Path(__file__).resolve().parent.parent / "opencode.json"),
        metavar="PATH",
        help="path to opencode.json (default: <project>/.opencode/opencode.json)",
    )
    ap.add_argument(
        "--acp-dir",
        default=str(default_acp_dir()),
        metavar="PATH",
        help="ACP registration directory (default: ~/Library/Developer/Xcode/CodingAssistant/ACP)",
    )
    ap.add_argument(
        "--agent", "--bin",
        dest="agent",
        default=DEFAULT_AGENT_BIN,
        metavar="PATH",
        help="full path to the agent binary registered with Xcode (default: %(default)s)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="print planned actions only"
    )
    ap.add_argument(
        "--prune", action="store_true",
        help="also remove OpenCode registrations no longer in the config",
    )
    ap.add_argument(
        "--overwrite", action="store_true",
        help="rewrite display name, agent, arguments, and environment of matched entries "
             "(default: keep the display name and any other environment variables)",
    )
    ap.add_argument(
        "--" + KEY_NAME,
        dest="key",
        metavar="KEY",
        default=None,
        help=f"set the LM Studio auth key directly (default: ${KEY_NAME} env var, then existing registrations)",
    )
    ap.add_argument(
        "--no-backup", action="store_true", help="skip the timestamped backup"
    )
    ap.add_argument(
        "--force", action="store_true",
        help="apply even if Xcode is running (not recommended)",
    )
    args = ap.parse_args()

    config_path = Path(args.config).expanduser().resolve()
    if not config_path.is_file():
        die(f"config not found: {config_path}")
    with open(config_path) as f:
        config = json.load(f)
    agents = config.get("agents") or {}
    if not agents:
        die(f"no 'agents' block in {config_path}")

    acp_dir = Path(args.acp_dir).expanduser()
    if not acp_dir.is_dir():
        die(f"ACP directory not found: {acp_dir} "
            "(add an agent in Xcode → Settings → Intelligence first, or pass --acp-dir)")

    entries = scan_entries(acp_dir, args.agent)
    oc_entries = [(u, d, p) for u, d, p, is_oc in entries if is_oc]
    token, token_src = resolve_token(args.key, entries)
    if not token:
        warn(f"{KEY_NAME} not found (cli, env, or registrations); registrations will omit it "
             f"(agents on providers that require auth will not work until it is added)")

    # Desired registrations: one base entry + one per agent in the config.
    desired = [("base", BASE_NAME)]
    for agent_id, agent in agents.items():
        agent = agent or {}
        model_ref = agent.get("model")
        if not model_ref:
            warn(f"agent '{agent_id}' has no 'model'; skipped")
            continue
        display = model_display(config, model_ref)
        desired.append((agent_id, f"{NAME_PREFIX}{display}"))

    def make_env(kind: str, existing_env: dict) -> dict:
        env = {} if args.overwrite else dict(existing_env)
        if kind != "base":
            env["OPENCODE_AGENT"] = kind
        if token:
            env[KEY_NAME] = token
        return env

    # Match desired registrations against existing ones.
    matched = set()
    plan = []  # (action, label, uuid_or_None, path_or_None, target_dict)
    for kind, gen_name in desired:
        hit = None
        for i, (u, d, p) in enumerate(oc_entries):
            if i in matched:
                continue
            denv = d.get("environment") or {}
            if kind == "base":
                # Any registration without OPENCODE_AGENT is the base entry,
                # regardless of its display name (the name may be customized).
                if "OPENCODE_AGENT" not in denv:
                    hit = i
                    break
            elif denv.get("OPENCODE_AGENT") == kind:
                hit = i
                break
        if hit is not None:
            matched.add(hit)
            u, d, p = oc_entries[hit]
            name = gen_name if args.overwrite else str(d.get("name") or gen_name)
            target = {
                "agent": args.agent,
                "arguments": [ACP_ARG],
                "environment": make_env(kind, d.get("environment") or {}),
                "name": name,
            }
            current = {k: d.get(k) for k in target}
            action = "update" if current != target else "ok"
            plan.append((action, f"{name}  [{kind}]", u, p, target))
        else:
            target = {
                "agent": args.agent,
                "arguments": [ACP_ARG],
                "environment": make_env(kind, {}),
                "name": gen_name,
            }
            plan.append(("create", f"{gen_name}  [{kind}]", None, None, target))

    stale = [e for i, e in enumerate(oc_entries) if i not in matched]

    # Report
    print(f"config: {config_path}")
    print(f"store:  {acp_dir}")
    print(f"agent:  {args.agent}")
    print(f"token:  {KEY_NAME} " + (f"found ({token_src})" if token else "MISSING"))
    print()
    for action, label, u, _, _ in plan:
        where = u or "new uuid"
        print(f"  [{action:>6}] {label}  ({where})")
    if stale:
        print()
        print("  stale OpenCode registrations (unmatched by the config):")
        for u, d, _ in stale:
            print(f"    - {u}  \"{d.get('name', '?')}\"  args={d.get('arguments', [])}")
        if not args.prune:
            print("    (rerun with --prune to remove them)")
    if not args.dry_run and stale and args.prune:
        for u, d, p in stale:
            plan.append(("prune", f"\"{d.get('name', '?')}\"", u, p, None))

    if not any(a in ("update", "create", "prune") for a, *_ in plan):
        print("\nNothing to do.")
        return
    if args.dry_run:
        print("\n(dry run — no changes written)")
        return

    if xcode_running() and not args.force:
        die("Xcode is running. Quit Xcode first so it picks up the changes (or pass --force at your own risk).", code=2)

    if not args.no_backup:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = acp_dir.parent / f"ACP-backup-{stamp}"
        shutil.copytree(acp_dir, backup)
        print(f"\nbackup: {backup}")

    for action, label, u, path, target in plan:
        if action == "create":
            path = acp_dir / f"{str(uuid.uuid4()).upper()}.plist"
            write_plist(path, target)
            print(f"  created {path.name}  {label}")
        elif action == "update":
            write_plist(path, target)
            print(f"  updated {path.name}  {label}")
        elif action == "prune":
            path.unlink()
            print(f"  pruned  {path.name}  {label}")

    print("\ndone. Open Xcode → Settings → Intelligence to verify, then start NEW conversations to use the agents.")


if __name__ == "__main__":
    main()
