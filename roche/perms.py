"""The bot's effective permissions, computed the way Discord does:
@everyone and role permissions for the server, then the channel's
overwrites (@everyone, then roles, then the member)."""
from __future__ import annotations

ADD_REACTIONS = 1 << 6
ADMINISTRATOR = 1 << 3
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
ATTACH_FILES = 1 << 15
READ_MESSAGE_HISTORY = 1 << 16
ALL = (1 << 53) - 1

NAMES = {
    VIEW_CHANNEL: "View Channel",
    SEND_MESSAGES: "Send Messages",
    ATTACH_FILES: "Attach Files",
    READ_MESSAGE_HISTORY: "Read Message History",
    ADD_REACTIONS: "Add Reactions",
}
NEEDED = (VIEW_CHANNEL, SEND_MESSAGES, ATTACH_FILES, READ_MESSAGE_HISTORY, ADD_REACTIONS)


def base_permissions(guild: dict, member: dict, user_id: str) -> int:
    if str(guild.get("owner_id")) == str(user_id):
        return ALL
    roles = {str(r["id"]): int(r.get("permissions") or 0) for r in guild.get("roles") or []}
    perms = roles.get(str(guild["id"]), 0)  # @everyone
    for rid in member.get("roles") or []:
        perms |= roles.get(str(rid), 0)
    return ALL if perms & ADMINISTRATOR else perms


def channel_permissions(base: int, guild_id: str, member: dict, user_id: str,
                        channel: dict) -> int:
    if base & ADMINISTRATOR or base == ALL:
        return ALL
    over = {str(o["id"]): o for o in channel.get("permission_overwrites") or []}
    perms = base
    everyone = over.get(str(guild_id))
    if everyone:
        perms = (perms & ~int(everyone["deny"])) | int(everyone["allow"])
    allow = deny = 0
    for rid in member.get("roles") or []:
        o = over.get(str(rid))
        if o:
            allow |= int(o["allow"])
            deny |= int(o["deny"])
    perms = (perms & ~deny) | allow
    mine = over.get(str(user_id))
    if mine:
        perms = (perms & ~int(mine["deny"])) | int(mine["allow"])
    return perms


def missing(perms: int, needed=NEEDED) -> list[str]:
    return [NAMES[p] for p in needed if not perms & p]
