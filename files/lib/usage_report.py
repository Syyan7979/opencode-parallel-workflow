"""Usage report over OpenCode's session database.

Reads opencode.db read-only and runs no inference. It stores nothing, and its
output carries identifiers and counts only: never prompts, session titles,
paths, tool inputs or error text.
"""
import csv
import json
import os
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

# A step that reprocesses this much uncached input, more than it read from cache.
COLD_TOKENS = 50_000
TOKEN_KEYS = ("input", "output", "reasoning", "cache_read", "cache_write")
UNAVAILABLE = {
    "allowance": "subscription allowance is not stored in the database",
    "retried_attempts": "a step records its latest retry only, with no tokens or cost for failed attempts",
    "request_ids": "provider request identifiers are not stored",
    "milestone_and_task": "would require reading prompt text",
}


def _xdg(name, default):
    return Path(os.environ.get(name) or Path.home() / default)


def default_db():
    return _xdg("XDG_DATA_HOME", ".local/share") / "opencode" / "opencode.db"


def default_prices():
    return _xdg("XDG_CACHE_HOME", ".cache") / "opencode" / "models.json"


def load_prices(path):
    """{(provider, model): cost per million tokens}, or {} without a catalog."""
    try:
        catalog = json.loads(Path(path).read_text())
        prices, modes = {}, {}
        for provider, entry in catalog.items():
            for model, info in (entry.get("models") or {}).items():
                if info.get("cost"):
                    prices[provider, model] = info["cost"]
                # A mode such as "fast" runs as its own model id, "<model>-fast".
                for mode, extra in ((info.get("experimental") or {}).get("modes") or {}).items():
                    if extra.get("cost"):
                        modes[provider, f"{model}-{mode}"] = extra["cost"]
        return {**modes, **prices}
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return {}


def estimate(tokens, price):
    """Cost at list price. Reasoning tokens are billed as output."""
    return (
        tokens["input"] * price.get("input", 0)
        + (tokens["output"] + tokens["reasoning"]) * price.get("output", 0)
        + tokens["cache_read"] * price.get("cache_read", price.get("input", 0))
        + tokens["cache_write"] * price.get("cache_write", price.get("input", 0))
    ) / 1_000_000


def _bucket():
    return {
        "steps": 0, **{key: 0 for key in TOKEN_KEYS}, "recorded_cost": 0.0,
        "estimated_cost": 0.0, "unpriced_steps": 0, "cold_steps": 0,
        "cold_input": 0, "max_context": 0, "compactions": 0, "tool_calls": 0,
        "tool_errors": 0, "guard_refusals": 0, "launches": 0, "follow_ups": 0,
    }


def _merge(into, other):
    for key, value in other.items():
        into[key] = max(into[key], value) if key == "max_context" else into[key] + value


def _load(text):
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _columns(db, table):
    return {row[1] for row in db.execute(f"pragma table_info({table})")}


def _tool(bucket, part):
    state = part.get("state") or {}
    name = part.get("name") or part.get("tool") or "?"
    bucket["tool_calls"] += 1
    refused = False
    if state.get("status") == "error":
        bucket["tool_errors"] += 1
        error = state.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        refused = "subagent-guard refused" in str(message)
        bucket["guard_refusals"] += refused
    # "task" is the older name of the subagent tool.
    if name in ("subagent", "task"):
        args = state.get("input") if isinstance(state.get("input"), dict) else {}
        made = state.get("metadata") or {}
        # A failed call counts only when it got as far as creating or reaching a child.
        if state.get("status") == "error" and not (made.get("sessionID") or made.get("sessionId")):
            return
        bucket["follow_ups" if args.get("sessionID") or args.get("task_id") else "launches"] += 1


def collect(db_path, since_ms=0, prices=None):
    """Aggregate every step and tool call created at or after since_ms."""
    prices = prices or {}
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=10)
    try:
        # One read transaction, so a running OpenCode cannot change totals midway.
        db.execute("begin")
        missing = [
            table for table, need in (
                ("session_v2", {"id", "parent_id", "agent", "project_id"}),
                ("session_message", {"id", "session_id", "type", "seq", "time_created", "data"}),
            ) if not need <= _columns(db, table)
        ]
        if missing:
            raise ValueError("unsupported database schema: " + ", ".join(missing))
        sessions = {
            row[0]: row[1:]
            for row in db.execute("select id, parent_id, agent, project_id from session_v2")
        }
        data = defaultdict(_bucket)  # (session, agent, provider, model, variant)
        errors, retries, copied = Counter(), Counter(), 0
        compactions = Counter()  # bucket key -> count
        seen = {}  # step fingerprint -> session that first had it
        # Sessions already under way when the window opens: their first step here can be a resume.
        previous = {row[0] for row in db.execute(
            "select distinct session_id from session_message where type='assistant' and time_created<?",
            (since_ms,))}
        latency = defaultdict(list)
        owner = {}  # message id -> bucket key
        parted = set()
        if {"message_id", "data", "type", "time_created"} <= _columns(db, "session_part"):
            parted = {row[0] for row in db.execute(
                "select distinct message_id from session_part where type='tool' and time_created>=?",
                (since_ms,))}
        query = ("select id, session_id, type, data from session_message "
                 "where type in ('assistant','compaction') and time_created>=? "
                 "order by session_id, seq")
        for message_id, session, kind, text in db.execute(query, (since_ms,)):
            if session not in sessions:
                continue
            step = _load(text)
            model = step.get("model") or {}
            agent = sessions[session][1] if kind == "compaction" else step.get("agent") or sessions[session][1]
            key = (session, agent or "?", model.get("providerID") or "?", model.get("id") or "?",
                   model.get("variant") or "default")
            raw = step.get("tokens") or {}
            cache = raw.get("cache") or {}
            tokens = {
                "input": raw.get("input") or 0, "output": raw.get("output") or 0,
                "reasoning": raw.get("reasoning") or 0,
                "cache_read": cache.get("read") or 0, "cache_write": cache.get("write") or 0,
            }
            # A forked or copied history repeats a step, to the millisecond, in another session.
            created = (step.get("time") or {}).get("created")
            if created and any(tokens.values()):
                mark = (kind, created, key[2], key[3], *tokens.values())
                if seen.setdefault(mark, session) != session:
                    copied += 1
                    continue
            bucket = data[key]
            for name in TOKEN_KEYS:
                bucket[name] += tokens[name]
            bucket["recorded_cost"] += step.get("cost") or 0
            price = prices.get((key[2], key[3]))
            if price:
                bucket["estimated_cost"] += estimate(tokens, price)
            # A compaction is a model call of its own: its usage counts, but it is not a step.
            if kind == "compaction":
                compactions[key] += 1
                continue
            owner[message_id] = key
            if step.get("error"):
                errors[str(step["error"].get("type") or "unknown")] += 1
            if step.get("retry"):
                retries[str((step["retry"].get("error") or {}).get("type") or "unknown")] += 1
            bucket["steps"] += 1
            if not price:
                bucket["unpriced_steps"] += 1
            context = tokens["input"] + tokens["cache_read"] + tokens["cache_write"]
            bucket["max_context"] = max(bucket["max_context"], context)
            # A session's first step is never a resume.
            if session in previous and tokens["input"] > max(COLD_TOKENS, tokens["cache_read"]):
                bucket["cold_steps"] += 1
                bucket["cold_input"] += tokens["input"]
            previous.add(session)
            when = step.get("time") or {}
            if when.get("created"):
                for name, end in (("first_token_ms", "firstToken"), ("step_ms", "completed")):
                    if when.get(end):
                        latency[name].append(when[end] - when["created"])
            if message_id not in parted:
                for part in step.get("content") or []:
                    if isinstance(part, dict) and part.get("type") == "tool":
                        _tool(bucket, part)
        for key, count in compactions.items():
            data[key]["compactions"] += count
        if parted:
            for message_id, text in db.execute(
                    "select message_id, data from session_part where type='tool' and time_created>=?",
                    (since_ms,)):
                if message_id in owner:
                    _tool(data[owner[message_id]], _load(text))
    finally:
        db.close()
    return sessions, data, errors, retries, copied, latency


def _root(sessions, session):
    seen = set()
    while session not in seen:
        seen.add(session)
        parent = sessions[session][0]
        if parent not in sessions:
            break
        session = parent
    return session


def _percentiles(values):
    values = sorted(values)
    if not values:
        return None
    return {name: values[min(len(values) - 1, int(len(values) * q))]
            for name, q in (("p50", 0.5), ("p90", 0.9))}


def build_report(db_path, since_days=30, prices_path=None, now=None):
    now = time.time() if now is None else now
    since = int((now - since_days * 86400) * 1000) if since_days else 0
    prices = load_prices(prices_path or default_prices())
    sessions, data, errors, retries, copied, latency = collect(db_path, since, prices)
    total, roles, models, families, rows = _bucket(), {}, {}, {}, []
    for (session, agent, provider, model, variant), bucket in data.items():
        parent, _, project = sessions[session]
        for group, key in ((roles, agent), (models, f"{provider}/{model}#{variant}"),
                           (families, _root(sessions, session))):
            _merge(group.setdefault(key, _bucket()), bucket)
        _merge(total, bucket)
        rows.append({
            "session": session, "parent": parent, "root": _root(sessions, session),
            "project": project, "agent": agent, "provider": provider, "model": model,
            "variant": variant, **bucket})
    return {
        "since_days": since_days,
        "sessions": len({row["session"] for row in rows}),
        "measured": "tokens, steps, context sizes, tool calls, compactions, recorded_cost",
        "estimated": "estimated_cost: list price from the model catalog; no tiered pricing",
        "unavailable": UNAVAILABLE,
        "total": total,
        "by_role": roles,
        "by_model": models,
        "by_family": families,
        "terminal_step_errors": dict(errors),
        "steps_with_retry": dict(retries),
        "copied_steps_skipped": copied,
        "latency": {name: _percentiles(values) for name, values in latency.items()},
        "session_rows": sorted(rows, key=lambda r: -r["estimated_cost"]),
    }


def write_csv(report, stream):
    fields = ["session", "parent", "root", "project", "agent", "provider", "model", "variant", *_bucket()]
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    writer.writerows(report["session_rows"])


def format_text(report, top=10):
    def line(name, b):
        context = b["input"] + b["cache_read"] + b["cache_write"]
        hit = f"{100 * b['cache_read'] / context:.0f}%" if context else "-"
        return (f"{name[:44]:44} {b['steps']:>7} {b['input']:>12,} {b['cache_read']:>14,} "
                f"{b['output'] + b['reasoning']:>11,} {hit:>5} {b['estimated_cost']:>9.2f} "
                f"{b['cold_steps']:>5} {b['compactions']:>5} {b['guard_refusals']:>5}")

    head = (f"{'':44} {'steps':>7} {'uncached':>12} {'cached':>14} {'output':>11} "
            f"{'hit':>5} {'est. $':>9} {'cold':>5} {'comp':>5} {'refus':>5}")
    window = f"last {report['since_days']} days" if report["since_days"] else "all history"
    out = [f"OpenCode usage, {window}: {report['sessions']} sessions", "", head,
           line("total", report["total"])]
    for title, group in (("by role", report["by_role"]), ("by model", report["by_model"]),
                         (f"top {top} session families", report["by_family"])):
        ranked = sorted(group.items(), key=lambda kv: (-kv[1]["estimated_cost"], -kv[1]["steps"]))
        if "families" in title:
            ranked = ranked[:top]
        out += ["", title, *(line(name, bucket) for name, bucket in ranked)]
    total = report["total"]
    out += ["", f"tool calls {total['tool_calls']:,} ({total['tool_errors']:,} errors, "
                f"{total['guard_refusals']:,} guard refusals); subagent launches "
                f"{total['launches']:,}, follow-ups {total['follow_ups']:,}",
            f"cold resumes: {total['cold_steps']} steps, {total['cold_input']:,} uncached tokens; "
            f"largest context {total['max_context']:,}",
            f"recorded cost ${total['recorded_cost']:.2f}; estimate excludes "
            f"{total['unpriced_steps']:,} steps with no catalog price"]
    if report["terminal_step_errors"]:
        out.append("step errors: " + ", ".join(
            f"{name} {count}" for name, count in sorted(report["terminal_step_errors"].items())))
    if report["steps_with_retry"]:
        out.append("steps that retried: " + ", ".join(
            f"{name} {count}" for name, count in sorted(report["steps_with_retry"].items())))
    if report["copied_steps_skipped"]:
        out.append(f"copied steps counted once: {report['copied_steps_skipped']:,}")
    out.append("not available: " + ", ".join(report["unavailable"]))
    return "\n".join(out)
