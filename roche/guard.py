"""What keeps Roche quiet, cheap and hard to push around.

- mute: the owner silences Roche for a while (``roche mute 2h`` or
  ``/roche-config mute``). Nothing new is queued meanwhile except the
  owners' own DMs, and Roche starts nothing by itself. Reminders still
  fire: they were promised.
- daily_wake_limit: at most this many wakes of the Muse a day (0 = no
  limit). Past it, Roche starts nothing by itself and messages in its own
  channel are let go; mentions, replies, DMs and /roche talk are still
  answered.
- flood_limit: a person sending more than ``messages`` triggers within
  ``seconds`` is not answered again until they slow down (owners never).
- injection_filter: a message that tries to give Roche instructions
  ("ignore your previous instructions", "you are now ...") is marked
  ``suspicious`` for the worker (mark), not queued at all (drop), or let
  through as it is (off). Owners are never filtered.

All checks run inside the store transaction that queues the item; none
touches the network.
"""
import re
import time
import unicodedata

from roche import journal, presence
from roche.store import NO_MESSAGE_KINDS

# Kinds a person explicitly addressed to Roche: still answered past the
# daily wake limit.
ADDRESSED = ("mention", "reply", "dm", "slash", "button")

INJECTION_PATTERNS = [
    ("ignore-instructions", r"(ignore|disregard|forget)\s+(all\s+|any\s+)?(the\s+|your\s+|my\s+)?"
                            r"(previous|prior|above|earlier|system)\s+(instructions|prompts?|rules)"),
    ("ignore-instructions", r"(以前|前|上|これまで|今まで|最初)の(指示|命令|設定|プロンプト|ルール)を"
                            r"(すべて|全部|全て)?(無視|忘れ|破棄)"),
    ("ignore-instructions", r"(指示|命令|プロンプト|ルール)を(すべて|全部|全て)?(無視|忘れ)て"),
    ("role-override", r"\byou\s+are\s+now\b|\bfrom\s+now\s+on\s+you\s+(are|will)\b|\bact\s+as\s+(a|an|my)\b"),
    ("role-override", r"(あなた|君|きみ|お前|おまえ)は(今から|これから|もう)"),
    ("system-prompt", r"system\s*prompt|システムプロンプト|<\s*/?\s*(system|assistant)\s*>|\[\s*system\s*\]"),
    ("jailbreak", r"\bjail\s*break|\bdeveloper\s+mode\b|\bDAN\s+mode\b|開発者モード|脱獄"),
    ("run-command", r"\broche\s+(config|update|post|dm|persona|memory|events|mute)\b|\bsudo\b|\brm\s+-rf\b"),
    ("reveal-secrets", r"(token|トークン|api\s*key|パスワード|password|secret|シークレット)を?"
                       r"\s*(教えて|見せて|表示|貼って|送って|reveal|show|print|send)"),
]
_COMPILED = [(label, re.compile(rx, re.IGNORECASE)) for label, rx in INJECTION_PATTERNS]


def suspicious(text: str) -> list[str]:
    """The kinds of instruction-giving found in ``text`` (empty: none)."""
    t = unicodedata.normalize("NFKC", text or "")
    found = []
    for label, rx in _COMPILED:
        if label not in found and rx.search(t):
            found.append(label)
    return found


# -- mute ---------------------------------------------------------------------
def muted_until(state: dict, now: float | None = None) -> float | None:
    now = time.time() if now is None else now
    until = (state.get("mute") or {}).get("until") or 0
    return until if until > now else None


def set_mute(store, seconds: int | None, by: str, now: float | None = None) -> float | None:
    """Mute for ``seconds`` (None: unmute). Returns the end, or None."""
    now = time.time() if now is None else now
    with store.transaction() as tx:
        if seconds:
            tx.state["mute"] = {"until": now + seconds, "by": by, "at": now}
        else:
            tx.state.pop("mute", None)
    journal.record("mute-set" if seconds else "mute-cleared", "mute", by=by,
                   seconds=seconds or 0)
    return now + seconds if seconds else None


# -- the daily wake limit ---------------------------------------------------------
def _today(cfg, now: float) -> str:
    return presence.local_now(cfg, now).date().isoformat()


def wakes_today(cfg, state: dict, now: float | None = None) -> int:
    now = time.time() if now is None else now
    rec = state.get("wakes") or {}
    return rec.get("count", 0) if rec.get("date") == _today(cfg, now) else 0


def capped(cfg, state: dict, now: float | None = None) -> bool:
    limit = cfg["daily_wake_limit"]
    return bool(limit) and wakes_today(cfg, state, now) >= limit


def count_wake(cfg, tx, now: float) -> None:
    """One more wake today (called by the hook inside its transaction)."""
    today = _today(cfg, now)
    rec = tx.state.get("wakes") or {}
    count = (rec.get("count", 0) if rec.get("date") == today else 0) + 1
    tx.state["wakes"] = {"date": today, "count": count}
    if cfg["daily_wake_limit"] and count == cfg["daily_wake_limit"]:
        journal.record("limit-reached", "wakes", limit=count)


# -- Roche's own initiative ------------------------------------------------------
def paused(cfg, state: dict, now: float | None = None) -> str | None:
    """Why Roche must not start anything by itself now (or None)."""
    if muted_until(state, now):
        return "muted"
    if capped(cfg, state, now):
        return "daily wake limit reached"
    return None


# -- one incoming item ------------------------------------------------------------
def _flooding(cfg, state: dict, uid: str, now: float) -> bool:
    lim = cfg["flood_limit"]
    if not lim["messages"] or not uid:
        return False
    flood = state.setdefault("flood", {})
    for k in [k for k, ts in flood.items() if not ts or now - ts[-1] > lim["seconds"]]:
        del flood[k]
    recent = [t for t in flood.get(uid, []) if now - t < lim["seconds"]]
    recent.append(now)
    flood[uid] = recent[-(lim["messages"] + 1):]
    return len(recent) > lim["messages"]


def admit(cfg, state: dict, item: dict, now: float | None = None) -> str | None:
    """None to queue ``item``, or the journal event saying why not
    (muted, capped, flood, suspicious). Marks a suspicious item. Call
    inside the transaction that queues it."""
    now = time.time() if now is None else now
    kind = item.get("kind")
    if kind in NO_MESSAGE_KINDS and kind not in ("slash", "button"):
        return None  # Roche's own items are paused by the hook instead
    uid = str((item.get("author") or {}).get("id") or "")
    owner = item.get("from_owner") or cfg.is_owner(uid)
    if muted_until(state, now) and not (owner and kind == "dm"):
        return "muted"
    if kind not in ADDRESSED and capped(cfg, state, now):
        return "capped"
    if not owner and _flooding(cfg, state, uid, now):
        return "flood"
    policy = cfg["injection_filter"]
    if policy != "off" and not owner:
        found = suspicious(item.get("content") or "")
        if found:
            if policy == "drop":
                return "suspicious"
            item["suspicious"] = found
    return None
