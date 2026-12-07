"""Reactions as the bot: the 👀 acknowledgement and the worker's emoji."""
from __future__ import annotations

import re
import urllib.parse

from roche import rest

POLICIES = ("often", "sometimes", "never")
MAX_PER_REPLY = 3


def emoji_path(emoji: str) -> str:
    """An emoji as Discord's reaction URL wants it: Unicode percent-encoded,
    a custom ``<:name:id>`` as ``name:id``."""
    e = emoji.strip()
    custom = re.fullmatch(r"<a?:(\w+):(\d+)>", e)
    if custom:
        e = f"{custom[1]}:{custom[2]}"
    return urllib.parse.quote(e, safe=":")


def add(client: rest.Client, channel_id: str, message_id: str, emoji: str) -> None:
    client.request("PUT", f"/channels/{channel_id}/messages/{message_id}"
                          f"/reactions/{emoji_path(emoji)}/@me")


def remove_own(client: rest.Client, channel_id: str, message_id: str, emoji: str) -> None:
    client.request("DELETE", f"/channels/{channel_id}/messages/{message_id}"
                             f"/reactions/{emoji_path(emoji)}/@me")


def acknowledge(cfg, client: rest.Client, item: dict) -> str | None:
    """Put the ack reaction on a freshly queued trigger. Returns an error
    text instead of raising: an ack must never stop the queueing."""
    emoji = cfg["ack_reaction"]
    if not emoji:
        return None
    try:
        add(client, item["channel_id"], item["message_id"], emoji)
    except rest.DiscordError as e:
        return f"ack reaction refused (HTTP {e.status})"
    return None


def unacknowledge(cfg, client: rest.Client, item: dict) -> None:
    """Take the ack reaction away once the trigger is settled, if asked to."""
    if cfg["ack_reaction"] and cfg["ack_remove"]:
        try:
            remove_own(client, item["channel_id"], item["message_id"], cfg["ack_reaction"])
        except rest.DiscordError:
            pass
