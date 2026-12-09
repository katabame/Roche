"""What people thought of Roche's messages, from their reactions.

Roche keeps a snippet of what it posted (``remember``), and the daemon
counts the reactions people add to those messages (MESSAGE_REACTION_ADD /
REMOVE, gateway mode). The weekly summary shows the messages people liked
and the ones they did not, and the persona refresh task carries them, so
the persona grows with how it is received.

feedback.json ($ROCHE_HOME, mode 600): {"messages": {message_id: {
  "channel", "text", "at", "emojis": {emoji: n}, "pos", "neg"}}},
the last KEEP of Roche's messages. Roche's own reactions (the "seen" mark,
the worker's) never count.
"""
import contextlib
import fcntl
import json
import os
import time

from roche import config

KEEP = 400
SNIPPET = 200
POSITIVE = {"👍", "❤", "😂", "🤣", "😆", "😊", "🥰", "😍", "🎉", "👏", "✨", "💯", "🙌",
            "😄", "😁", "🥳", "💕", "♥", "⭐", "🙏", "💖", "😻", "🫶", "🤗", "😹", "👌", "🔥"}
NEGATIVE = {"👎", "😕", "😒", "🙄", "😞", "❌", "😠", "😡", "💢", "😓", "🫤"}


def path():
    return config.home() / "feedback.json"


def read() -> dict:
    try:
        data = json.loads(path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("messages", {})
    return data


@contextlib.contextmanager
def changing():
    home = config.ensure_home()
    fd = os.open(home / "feedback.json.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = read()
        yield data
        config.atomic_write(path(), json.dumps(data, ensure_ascii=False))
    finally:
        os.close(fd)


def remember(channel_id: str, sent: list[tuple[str, str]], now: float | None = None) -> None:
    """Roche posted these [(message_id, text)]."""
    now = time.time() if now is None else now
    sent = [(mid, text) for mid, text in sent if (text or "").strip()]
    if not sent:
        return
    try:
        with changing() as data:
            msgs = data["messages"]
            for mid, text in sent:
                msgs[str(mid)] = {"channel": str(channel_id), "text": " ".join(text.split())[:SNIPPET],
                                  "at": now, "emojis": {}, "pos": 0, "neg": 0}
            for old in sorted(msgs, key=lambda m: msgs[m]["at"])[:-KEEP]:
                del msgs[old]
    except OSError:
        pass  # feedback is a nicety: never fail a reply for it


def emoji_name(e: dict) -> str:
    if e.get("id"):
        return f":{e.get('name') or 'emoji'}:"
    return e.get("name") or "?"


def _kind(name: str) -> str | None:
    """pos / neg / None; skin tones and the emoji variation mark ignored."""
    base = "".join(ch for ch in name if ch != "\ufe0f" and not 0x1F3FB <= ord(ch) <= 0x1F3FF)
    if base in POSITIVE:
        return "pos"
    if base in NEGATIVE:
        return "neg"
    return None


def react(d: dict, bot_id: str, added: bool) -> bool:
    """A MESSAGE_REACTION_ADD / REMOVE event; True if it counted."""
    if str(d.get("user_id")) == bot_id:
        return False
    if added and d.get("message_author_id") and str(d["message_author_id"]) != bot_id:
        return False
    mid = str(d.get("message_id"))
    if mid not in read()["messages"]:
        return False
    name = emoji_name(d.get("emoji") or {})
    with changing() as data:
        rec = data["messages"].get(mid)
        if rec is None:
            return False
        step = 1 if added else -1
        rec["emojis"][name] = max(0, rec["emojis"].get(name, 0) + step)
        if not rec["emojis"][name]:
            del rec["emojis"][name]
        kind = _kind(name)
        if kind:
            rec[kind] = max(0, rec[kind] + step)
    return True


def summary(days: float, now: float | None = None, top: int = 3) -> dict:
    """Liked and disliked messages of the last ``days``."""
    now = time.time() if now is None else now
    msgs = [m for m in read()["messages"].values() if now - m["at"] < days * 86400]
    reacted = [m for m in msgs if m["emojis"]]

    def row(m):
        return {"text": m["text"], "reactions": m["emojis"],
                "days_ago": int((now - m["at"]) // 86400)}

    liked = sorted([m for m in reacted if m["pos"] > m["neg"]], key=lambda m: (-m["pos"], -m["at"]))
    disliked = sorted([m for m in reacted if m["neg"] > 0], key=lambda m: (-m["neg"], -m["at"]))
    return {"messages": len(msgs), "with_reactions": len(reacted),
            "reactions": sum(sum(m["emojis"].values()) for m in reacted),
            "liked": [row(m) for m in liked[:top]],
            "disliked": [row(m) for m in disliked[:top]]}
