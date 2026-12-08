"""Discord embeds for what Roche itself sends: the daily report, update
news, reminders and the slash command answers.

The worker's own replies stay plain messages: they are conversation.
Every embed has a plain-text form (``to_text``) for the terminal, and for
a channel where the bot may not embed links (then ``send`` falls back).
"""
import datetime as dt

from roche import rest

COLORS = {
    "roche": 0xB497E7,  # Roche's own: lavender
    "ok": 0x57F287,
    "warn": 0xFEE75C,
    "bad": 0xED4245,
    "info": 0x5865F2,
}
MISSING_PERMISSIONS = 50013

# Discord's limits
TITLE, DESCRIPTION, FIELDS, FIELD_NAME, FIELD_VALUE, FOOTER, TOTAL = (
    256, 4096, 25, 256, 1024, 2048, 6000)


def _cut(text, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def field(name: str, value, inline: bool = True) -> dict:
    return {"name": _cut(name, FIELD_NAME), "value": _cut(value if value != "" else "-", FIELD_VALUE),
            "inline": inline}


def make(title: str | None = None, description: str | None = None, *, fields=(),
         color: str = "roche", footer: str | None = None, timestamp: float | None = None) -> dict:
    e = {"color": COLORS[color]}
    if title:
        e["title"] = _cut(title, TITLE)
    if description:
        e["description"] = _cut(description, DESCRIPTION)
    fields = list(fields)[:FIELDS]
    if fields:
        e["fields"] = fields
    if footer:
        e["footer"] = {"text": _cut(footer, FOOTER)}
    if timestamp is not None:
        e["timestamp"] = dt.datetime.fromtimestamp(timestamp, dt.UTC).isoformat()
    # Stay under the total limit by trimming the longest part, the description.
    over = size(e) - TOTAL
    if over > 0 and "description" in e:
        e["description"] = _cut(e["description"], max(1, len(e["description"]) - over))
    return e


def size(e: dict) -> int:
    n = len(e.get("title", "")) + len(e.get("description", ""))
    n += len((e.get("footer") or {}).get("text", ""))
    return n + sum(len(f["name"]) + len(f["value"]) for f in e.get("fields") or [])


def to_text(e: dict) -> str:
    lines = []
    if e.get("title"):
        lines.append(e["title"])
    if e.get("description"):
        lines.append(e["description"])
    lines += [f"・{f['name']}: {f['value']}" for f in e.get("fields") or []]
    if e.get("footer"):
        lines.append(e["footer"]["text"])
    return "\n".join(lines)


def send(client, channel_id: str, e: dict, *, content: str = "",
         allowed_mentions: dict | None = None) -> dict:
    """Post an embed; where the bot may not embed links, the same as text."""
    mentions = allowed_mentions or {"parse": []}
    try:
        return client.post(f"/channels/{channel_id}/messages",
                           {"content": content, "embeds": [e], "allowed_mentions": mentions})
    except rest.DiscordError as err:
        code = err.body.get("code") if isinstance(err.body, dict) else None
        if err.status != 403 or code != MISSING_PERMISSIONS:
            raise
    text = (content + "\n" if content else "") + to_text(e)
    return client.post(f"/channels/{channel_id}/messages",
                       {"content": _cut(text, 2000), "allowed_mentions": mentions})
