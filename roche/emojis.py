"""The servers' custom emoji, kept in the state so the worker can use
them in replies and reactions (``<:name:id>``, ``<a:name:id>`` animated).

The gateway daemon fills it from GUILD_CREATE and GUILD_EMOJIS_UPDATE;
the REST poller fetches each server's list about once an hour.
"""
from __future__ import annotations

PER_GUILD = 60  # at most this many per server go into a wake payload


def tags(emojis: list) -> list[str]:
    out = []
    for e in emojis or []:
        if not e.get("id") or not e.get("name") or e.get("available") is False:
            continue
        out.append(f"<{'a' if e.get('animated') else ''}:{e['name']}:{e['id']}>")
    return out


def save(store, guild_id: str, emojis: list) -> bool:
    """Record a server's emoji; True when the list changed."""
    new = tags(emojis)
    with store.transaction() as tx:
        allg = tx.state.setdefault("emojis", {})
        if allg.get(str(guild_id)) == new:
            return False
        allg[str(guild_id)] = new
        return True


def for_items(state: dict, items: list[dict]) -> dict:
    """{guild_id: [tags]} for the servers the items come from."""
    allg = state.get("emojis") or {}
    out = {}
    for it in items:
        gid = it.get("guild_id")
        if gid and gid in allg and gid not in out and allg[gid]:
            out[gid] = allg[gid][:PER_GUILD]
    return out
