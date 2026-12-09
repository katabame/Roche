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

from roche import __version__, daemon, embeds, presence, reminders, rest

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
    sub = (data.get("options") or [{}])[0]
    opts = {o["name"]: o.get("value") for o in sub.get("options") or []}
    match d.get("type"), data.get("name"):
        case 2, "roche":
            return sub.get("name"), opts, user
        case 2, "roche-config":
            return f"config:{sub.get('name')}", opts, user
        case 4, "roche-config":  # the owner is typing a setting's name
            focused = next((o for o in sub.get("options") or [] if o.get("focused")), {})
            return "complete:config", {"typed": focused.get("value", "")}, user
        case 3, _ if str(data.get("custom_id", "")).startswith(BUTTON_PREFIX):
            return "button", button_options(d), user
    return None, {}, user


BUTTON_PREFIX = "roche:b:"


def button_options(d: dict) -> dict:
    """The pressed button's label and the message it is on."""
    msg = d.get("message") or {}
    cid = (d.get("data") or {}).get("custom_id")
    label = ""
    for row in msg.get("components") or []:
        for c in row.get("components") or []:
            if c.get("custom_id") == cid:
                label = c.get("label") or ""
    return {"label": label or cid, "message_id": str(msg.get("id") or ""),
            "message_content": (msg.get("content") or "")[:500]}


def acknowledge(client, d: dict) -> None:
    """Take a button press without any visible answer."""
    respond(client, d, {"type": 6})


def suggestions(client, d: dict, choices: list[dict]) -> None:
    respond(client, d, {"type": 8, "data": {"choices": choices}})


def respond(client, d: dict, body: dict, files=None) -> None:
    client.post(f"/interactions/{d['id']}/{d['token']}/callback", body, files=files)


def defer(client, d: dict) -> None:
    respond(client, d, {"type": 5})  # "Roche is thinking..."


def say_privately(client, d: dict, answer: str | dict, files=None) -> None:
    """Answer only the person who used the command: text or an embed
    (with ``files`` [(name, bytes, content_type)] attached)."""
    data = {"flags": EPHEMERAL, "allowed_mentions": {"parse": []}}
    if isinstance(answer, dict):
        data["embeds"] = [answer]
    else:
        data["content"] = answer[:2000]
    if files:
        data["attachments"] = [{"id": i, "filename": f[0]} for i, f in enumerate(files)]
    respond(client, d, {"type": 4, "data": data}, files=files)


def status_embed(cfg, snap) -> dict:
    """``snap``: a Store snapshot (queue and state)."""
    state = snap.state
    st = daemon.status()
    pres, source = presence.effective(cfg)
    lat = [x["total"] for x in (state.get("latency") or [])[-50:] if not x.get("backfilled")]
    ready = st.get("state") == "ready"
    fields = [
        embeds.field("接続", ("🟢 " if ready else "🟡 ") + (st.get("state") or "?")
                     + (f"\n{_ago(st.get('since'))}から" if st.get("since") else "")),
        embeds.field("待っている呼びかけ", f"{len(snap.queue)}件"),
    ]
    if lat:
        lat.sort()
        fields.append(embeds.field("最近の返信までの時間", f"中央値 {lat[len(lat) // 2]:.1f}秒"))
    fields.append(embeds.field("ステータス", f"{presence.describe(pres)}（{source}）", inline=False))
    return embeds.make("Roche の様子", fields=fields, color="roche" if ready else "warn",
                       footer=f"Roche {__version__}")


def reminders_embed(state: dict, user_id: str) -> dict:
    mine = reminders.listing(state, user_id)
    if not mine:
        return embeds.make("⏰ あなたのリマインダー",
                           "ありません。`/roche talk` で「明日9時に起こして」のように頼めます。")
    lines = [f"**<t:{r['at']}:f>**（<t:{r['at']}:R>）\n{r['text'][:120]}" for r in mine[:15]]
    if len(mine) > 15:
        lines.append(f"ほか {len(mine) - 15} 件")
    return embeds.make("⏰ あなたのリマインダー", "\n\n".join(lines),
                       footer=f"{len(mine)} 件")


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
