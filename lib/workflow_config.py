#!/usr/bin/env python3
"""Config edits for the opencode-parallel-workflow installer.

    workflow_config.py merge-config CONFIG_DIR PACKAGE_CONFIG_JSON [--dry-run]
    workflow_config.py agents-md CONFIG_DIR BLOCK_FILE
    workflow_config.py rewrite-paths CONFIG_DIR FILE [FILE ...]

merge-config edits the global opencode.json (or opencode.jsonc) in place and keeps everything else
in it: providers, models, MCP servers, plugins, top-level permissions, other agents. It sets
default_agent, replaces the orchestrator and implementer entries, and adds the leaf-agent rules to
build, general, and explore. An agent written in the older `agent` (v1) form gets its rule in that
form, because an `agents` entry with the same name would replace the whole v1 entry. With
--dry-run it only checks that the config parses and merges, and writes nothing.

agents-md adds the workflow section to AGENTS.md between markers, or refreshes that section on a
reinstall. rewrite-paths points the `~/.config/opencode` paths in the prompts at CONFIG_DIR.
"""
import copy
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

START = "<!-- opencode-parallel-workflow:start"
END = "<!-- opencode-parallel-workflow:end -->"
CANDIDATES = ("opencode.json", "opencode.jsonc", "config.json")
V1_PERMISSION = {"subagent": "task", "shell": "bash"}


class Abort(Exception):
    pass


def strip_jsonc(text):
    """JSON with comments and trailing commas -> plain JSON text."""
    text = text.lstrip("﻿")
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
        elif c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise Abort("unterminated /* comment")
            i = j + 2
        else:
            out.append(c)
            i += 1
    plain = "".join(out)
    # Drop commas that directly precede } or ] (outside strings).
    out, i, n, in_str = [], 0, len(plain), False
    while i < n:
        c = plain[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(plain[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif c == ",":
            j = i + 1
            while j < n and plain[j] in " \t\r\n":
                j += 1
            if j >= n or plain[j] not in "}]":
                out.append(c)
        else:
            out.append(c)
        i += 1
    return "".join(out)


def pick_config(config_dir):
    existing = [config_dir / name for name in CANDIDATES if (config_dir / name).is_file()]
    if not existing:
        return config_dir / "opencode.json", []
    chosen = existing[0]
    return chosen, [p for p in existing if p != chosen]


def indent_of(text):
    for line in text.splitlines()[1:]:
        stripped = line.lstrip(" ")
        if stripped and len(stripped) < len(line):
            return len(line) - len(stripped)
        if line.startswith("\t"):
            return "\t"
    return 2


def merge(config, package):
    notes = []
    if not isinstance(config, dict):
        raise Abort("the config's top level is not an object")
    previous = config.get("default_agent")
    if previous not in (None, package["default_agent"]):
        notes.append(f"default agent changed from '{previous}' to '{package['default_agent']}'")
    config["default_agent"] = package["default_agent"]

    agents = config.setdefault("agents", {})
    if not isinstance(agents, dict):
        raise Abort("'agents' is not an object")
    legacy = config.get("agent") if isinstance(config.get("agent"), dict) else {}

    for name, entry in package["replace_agents"].items():
        if name in agents or name in legacy:
            notes.append(f"your existing '{name}' agent settings are replaced by the workflow's")
        agents[name] = copy.deepcopy(entry)

    for name, rules in package["add_rules"].items():
        if name in agents:
            entry = agents[name]
            if not isinstance(entry, dict):
                raise Abort(f"agents.{name} is not an object")
            permissions = entry.setdefault("permissions", [])
            if not isinstance(permissions, list):
                raise Abort(f"agents.{name}.permissions is not a list")
            for rule in rules:
                if rule not in permissions:
                    permissions.append(copy.deepcopy(rule))
        elif name in legacy:
            entry = legacy[name]
            if not isinstance(entry, dict):
                raise Abort(f"agent.{name} is not an object")
            permission = entry.get("permission")
            if permission is None:
                permission = entry["permission"] = {}
            elif isinstance(permission, str):
                permission = entry["permission"] = {"*": permission}
            elif not isinstance(permission, dict):
                raise Abort(f"agent.{name}.permission is neither an object nor a string")
            for rule in rules:
                key = V1_PERMISSION.get(rule["action"], rule["action"])
                if permission.get(key) not in (None, rule["effect"]):
                    notes.append(f"agent '{name}': '{key}' permission changed to '{rule['effect']}'")
                permission[key] = rule["effect"]
        else:
            agents[name] = {"permissions": copy.deepcopy(rules)}
    return notes


def merge_config(config_dir, package_file, dry_run=False):
    config_dir = Path(config_dir)
    package = json.loads(Path(package_file).read_text(encoding="utf-8"))
    target, others = pick_config(config_dir)
    notes = [f"{p.name} also exists; the workflow settings went into {target.name}" for p in others]
    original = target.read_text(encoding="utf-8") if target.exists() else ""
    if original.strip():
        plain = strip_jsonc(original)
        try:
            config = json.loads(plain)
        except json.JSONDecodeError as error:
            raise Abort(f"cannot parse {target}: {error}") from None
        if plain.strip() != original.lstrip("﻿").strip() and target.suffix == ".jsonc":
            notes.append(f"comments in {target.name} were not kept (the original is in the backup)")
    else:
        config = {"$schema": "https://opencode.ai/config.json"}
    notes += merge(config, package)
    text = json.dumps(config, indent=indent_of(original) if original.strip() else 2, ensure_ascii=False) + "\n"
    json.loads(text)
    if dry_run:
        print(f"config {target}")
        return
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=config_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        if target.exists():
            shutil.copymode(target, tmp)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    print(f"config {target}")
    for note in notes:
        print(f"note {note}")


def agents_md(config_dir, block_file):
    path = Path(config_dir) / "AGENTS.md"
    block = Path(block_file).read_text(encoding="utf-8").rstrip("\n") + "\n"
    if path.exists():
        text = path.read_text(encoding="utf-8")
        start = text.find(START)
        end = text.find(END, start) if start >= 0 else -1
        if start >= 0 and end >= 0:
            text = text[:start] + block.rstrip("\n") + text[end + len(END):]
        elif text.strip():
            text = text.rstrip("\n") + "\n\n" + block
        else:
            text = block
    else:
        text = block
    path.write_text(text, encoding="utf-8")
    print(f"agents-md {path}")


def rewrite_paths(config_dir, files):
    for name in files:
        path = Path(name)
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("~/.config/opencode", str(config_dir)), encoding="utf-8")


def main(argv):
    if len(argv) in (3, 4) and argv[0] == "merge-config" and argv[3:] in ([], ["--dry-run"]):
        merge_config(argv[1], argv[2], dry_run=argv[3:] == ["--dry-run"])
    elif len(argv) == 3 and argv[0] == "agents-md":
        agents_md(argv[1], argv[2])
    elif len(argv) >= 3 and argv[0] == "rewrite-paths":
        rewrite_paths(argv[1], argv[2:])
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Abort as error:
        print(f"workflow_config: {error}", file=sys.stderr)
        sys.exit(1)
