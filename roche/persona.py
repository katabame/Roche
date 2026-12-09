"""Keeping the persona fresh.

The persona file was written once, at setup. Every ``persona_refresh_days``
the hook gives the worker a "persona-refresh" task, in a wake with no
messages waiting (it never slows a reply). The worker writes who it is
now with ``roche persona set -``, or ``roche persona keep`` when nothing
changed. Every older version is kept in persona-history/ (the last
HISTORY_KEEP), so the owner can look back and ``roche persona restore``.
"""
import datetime as dt
import difflib
import time
from pathlib import Path

from roche import config, journal, rest

LIMIT = 12000        # what the hook passes on (hook.PERSONA_LIMIT)
MIN_LINES, MAX_LINES = 3, 60
HISTORY_KEEP = 30
ASK_AGAIN = 6 * 3600  # a task not done is offered again after this long
DEFAULT_FILE = "persona.md"


class Refused(ValueError):
    pass


def path(cfg) -> Path:
    return Path(cfg.persona_path() or config.home() / DEFAULT_FILE)


def history_dir() -> Path:
    return config.home() / "persona-history"


def read(cfg) -> str:
    try:
        return path(cfg).read_text(encoding="utf-8")
    except OSError:
        return ""


def check(text: str) -> str:
    text = text.strip() + "\n"
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not MIN_LINES <= len(lines) <= MAX_LINES:
        raise Refused(f"a persona has {MIN_LINES} to {MAX_LINES} lines (this one has {len(lines)})")
    if len(text) > LIMIT:
        raise Refused(f"a persona is at most {LIMIT} characters (this one has {len(text)})")
    if rest.scrub_secrets(text, None):
        raise Refused("the persona looks like it holds a secret: not saved")
    return text


def _mark(store, **fields) -> None:
    with store.transaction() as tx:
        rec = tx.state.get("persona") or {}
        rec.update(fields)
        tx.state["persona"] = rec


def write(cfg, store, text: str, *, by: str, now: float | None = None) -> dict:
    """Save a new persona (the old one goes to the history)."""
    now = time.time() if now is None else now
    text = check(text)
    old = read(cfg)
    target = path(cfg)
    if old.strip() == text.strip():
        _mark(store, refreshed_at=now)
        journal.record("persona-kept", "persona", by=by)
        return {"status": "unchanged"}
    config.ensure_home()
    if old:
        hist = history_dir()
        hist.mkdir(mode=0o700, exist_ok=True)
        stamp = dt.datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S-%f")[:-3]
        name = hist / f"persona-{stamp}.md"
        n = 1
        while name.exists():  # two saves in one millisecond: keep both
            name = hist / f"persona-{stamp}-{n}.md"
            n += 1
        config.atomic_write(name, old)
        for f in sorted(hist.glob("persona-*.md"))[:-HISTORY_KEEP]:
            f.unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    config.atomic_write(target, text)
    if not cfg["persona_file"]:
        raw = config.load_raw()
        raw["persona_file"] = str(target)
        config.save(raw)
    added, removed = diff_counts(old, text)
    _mark(store, refreshed_at=now)
    journal.record("persona-updated", "persona", by=by, added=added, removed=removed)
    return {"status": "updated", "file": str(target), "added_lines": added,
            "removed_lines": removed}


def keep(store, *, by: str, now: float | None = None) -> None:
    _mark(store, refreshed_at=time.time() if now is None else now)
    journal.record("persona-kept", "persona", by=by)


def diff_counts(old: str, new: str) -> tuple[int, int]:
    added = removed = 0
    for ln in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if ln.startswith("+") and not ln.startswith("+++"):
            added += 1
        elif ln.startswith("-") and not ln.startswith("---"):
            removed += 1
    return added, removed


def history() -> list[Path]:
    return sorted(history_dir().glob("persona-*.md"), reverse=True)


# -- the hook -----------------------------------------------------------------
def refresh_task(cfg, store, now: float, *, dry: bool = False) -> dict | None:
    """The task for the worker when the persona is due a refresh."""
    days = cfg["persona_refresh_days"]
    if not days or not cfg["persona_file"]:
        return None  # off, or no persona was ever set up
    rec = store.read().state.get("persona") or {}
    if not rec.get("refreshed_at"):
        # Count from the file's own date the first time (no rush after setup).
        try:
            rec["refreshed_at"] = path(cfg).stat().st_mtime
        except OSError:
            rec["refreshed_at"] = 0
    if now - rec["refreshed_at"] < days * 86400 or now - rec.get("asked_at", 0) < ASK_AGAIN:
        return None
    if not dry:
        _mark(store, asked_at=now)
    task = {"kind": "persona-refresh", "file": str(path(cfg)),
            "last_refreshed_days_ago": (int((now - rec["refreshed_at"]) // 86400)
                                        if rec["refreshed_at"] else None)}
    if cfg["reaction_feedback"]:
        from roche import feedback

        try:
            fb = feedback.summary(max(days, 7), now)
        except OSError:
            fb = None
        if fb and fb["with_reactions"]:
            # How people received what you said lately: lean into what they liked.
            task["feedback"] = fb
    return task
