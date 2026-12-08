"""The /roche slash command.

/roche talk <message>   talk to Roche: Discord shows "thinking..." at once
                        and the worker's answer replaces it
/roche status           how Roche is doing (only you see it)
/roche reminders        your reminders (only you see it)
/roche-config ...       the owners change settings (see slash_config.py)

The daemon registers the command in each server (guild commands apply at
once), answers status / reminders itself, and queues talk as a "slash"
item: the worker answers it with `roche reply` like any trigger, and the
CLI sends that through the interaction (within 15 minutes; later as a
normal message with a mention).
"""

import hashlib
import json
import time

from roche import __version__, daemon, presence, reminders, rest

COMMAND = {
    "name": "roche",
    "description": "Roche と話す・様子を見る",
    "type": 1,
    "dm_permission": False,
    "options": [
        {"type": 1, "name": "talk", "description": "Roche に話しかける",
         "options": [{"type": 3, "name": "message", "description": "話しかける内容",
                      "required": True, "max_length": 2000}]},
        {"type": 1, "name": "status", "description": "Roche の様子（自分にだけ表示）"},
        {"type": 1, "name": "reminders", "description": "自分のリマインダー（自分にだけ表示）"},
    ],
}
EPHEMERAL = 1 << 6
TOKEN_LIFE = 14 * 60  # an interaction token works for 15 minutes


def commands() -> list[dict]:
    from roche import slash_config

    return [COMMAND, slash_config.COMMAND]


def command_hash() -> str:
    return hashlib.sha256(json.dumps(commands(), sort_keys=True).encode()).hexdigest()[:12]


def register(client, app_id: str, guild_id: str) -> None:
    client.request("PUT", f"/applications/{app_id}/guilds/{guild_id}/commands", commands())


def unregister(client, app_id: str, guild_id: str) -> None:
    client.request("PUT", f"/applications/{app_id}/guilds/{guild_id}/commands", [])


def parse(d: dict) -> tuple[str | None, dict, dict]:
    """(subcommand, its options, the user) of an INTERACTION_CREATE; the
    subcommands of /roche-config come as "config:<name>"."""
    data = d.get("data") or {}
    user = (d.get("member") or {}).get("user") or d.get("user") or {}
    if d.get("type") != 2:
        return None, {}, user
    sub = (data.get("options") or [{}])[0]
    opts = {o["name"]: o.get("value") for o in sub.get("options") or []}
    match data.get("name"):
        case "roche":
            return sub.get("name"), opts, user
        case "roche-config":
            return f"config:{sub.get('name')}", opts, user
    return None, {}, user


def respond(client, d: dict, body: dict) -> None:
    client.post(f"/interactions/{d['id']}/{d['token']}/callback", body)


def defer(client, d: dict) -> None:
    respond(client, d, {"type": 5})  # "Roche is thinking..."


def say_privately(client, d: dict, text: str) -> None:
    respond(client, d, {"type": 4, "data": {"content": text[:2000], "flags": EPHEMERAL,
                                            "allowed_mentions": {"parse": []}}})


def status_text(cfg, snap) -> str:
    """``snap``: a Store snapshot (queue and state)."""
    state = snap.state
    st = daemon.status()
    pres, _ = presence.effective(cfg)
    lat = [x["total"] for x in (state.get("latency") or [])[-50:] if not x.get("backfilled")]
    lines = [f"Roche {__version__}",
             f"・接続: {st.get('state') or '?'}"
             + (f"（{_ago(st.get('since'))}から）" if st.get("since") else ""),
             f"・ステータス: {presence.describe(pres)}",
             f"・待っている呼びかけ: {len(snap.queue)}件"]
    if lat:
        lat.sort()
        lines.append(f"・最近の返信までの時間: 中央値 {lat[len(lat) // 2]:.1f}秒")
    return "\n".join(lines)


def reminders_text(state: dict, user_id: str) -> str:
    mine = reminders.listing(state, user_id)
    if not mine:
        return "リマインダーはありません。`/roche talk` で「明日9時に起こして」のように頼めます。"
    return "\n".join(["あなたのリマインダー:"] + [
        f"・<t:{r['at']}:f>（<t:{r['at']}:R>）{r['text'][:80]}" for r in mine[:15]])


def _ago(ts) -> str:
    if not ts:
        return "?"
    return f"<t:{int(ts)}:R>"


# -- answering a "slash" item -----------------------------------------------
def usable(item: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return bool(item.get("interaction_token")) and now - item["queued_at"] < TOKEN_LIFE


def edit_original(client, item: dict, body: dict, files=None) -> dict:
    return client.request(
        "PATCH", f"/webhooks/{item['application_id']}/{item['interaction_token']}"
                 "/messages/@original", body, files=files)


def followup(client, item: dict, body: dict) -> dict:
    return client.post(f"/webhooks/{item['application_id']}/{item['interaction_token']}",
                       body)


def delete_original(client, item: dict) -> None:
    try:
        client.request("DELETE", f"/webhooks/{item['application_id']}/"
                                 f"{item['interaction_token']}/messages/@original")
    except rest.DiscordError:
        pass
