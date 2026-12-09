"""One REST polling pass (rest mode), run by the hook every
``rest_poll_interval`` seconds.

Cheap by design: one channel list (plus active threads) per server, and
a message fetch only for channels whose ``last_message_id`` moved past
the last one seen. Owners' DM channels are opened once and then fetched
every pass (a bot cannot list its DM channels over REST).
"""

import time

from roche import emojis, reactions, rest, triggers
from roche.gateway import TEXT_CHANNEL_TYPES, fetch_after

FORBIDDEN_RETRY = 3600
EMOJI_REFRESH = 3600


def _bot_id(cfg, client) -> str:
    return cfg["bot_user_id"] or str(client.get("/users/@me")["id"])


def ensure_owner_dms(cfg, client, store) -> None:
    known = {v.get("user_id") for v in store.read().state["dm_channels"].values()}
    for owner in cfg["owner_ids"]:
        if owner in known:
            continue
        ch = client.post("/users/@me/channels", {"recipient_id": owner})
        with store.transaction() as tx:
            rec = (ch.get("recipients") or [{}])[0]
            tx.state["dm_channels"][str(ch["id"])] = {
                "user_id": owner,
                "name": rec.get("global_name") or rec.get("username") or ""}


def poll(cfg, client: rest.Client, store, *, init: bool = False,
         now: float | None = None) -> dict:
    """Scan once. With ``init`` only record where every channel is now."""
    now = time.time() if now is None else now
    stats = {"channels": 0, "fetched": 0, "queued": 0, "errors": []}
    bot_id = _bot_id(cfg, client)
    snapshot = store.read().state
    # The very first pass only records where every channel is.
    init = init or "last_poll" not in snapshot
    last_seen = snapshot["last_seen"]
    forbidden = dict(snapshot.get("forbidden") or {})

    guilds = client.get("/users/@me/guilds") or []
    names = {str(g["id"]): g.get("name", str(g["id"])) for g in guilds}
    gids = [g for g in (cfg["guild_ids"] or list(names)) if g in names]

    targets = []  # (channel_id, after, channel_name, guild_id, parent_id, is_dm)
    threads: set[str] = set()
    record = {}
    emojis_at = dict(snapshot.get("emojis_at") or {})
    for gid in gids:
        if now - emojis_at.get(gid, 0) > EMOJI_REFRESH:
            emojis_at[gid] = now
            try:
                emojis.save(store, gid, client.get(f"/guilds/{gid}/emojis") or [])
            except rest.DiscordError:
                pass
        chans = client.get(f"/guilds/{gid}/channels") or []
        try:
            chans += (client.get(f"/guilds/{gid}/threads/active") or {}).get("threads", [])
        except rest.DiscordError:
            pass
        cname = {str(c["id"]): c.get("name", "") for c in chans}
        for c in chans:
            cid, lm = str(c["id"]), c.get("last_message_id")
            if c.get("type") not in TEXT_CHANNEL_TYPES:
                continue
            stats["channels"] += 1
            if init or not lm:
                # Empty channels are recorded as "0" so their first message
                # is fetched like any other.
                if init or cid not in last_seen:
                    record[cid] = str(lm or "0")
                continue
            # A channel never seen (made, or opened to the bot, since the
            # last pass): fetch its recent messages; stale_seconds keeps
            # old ones from being answered.
            after = last_seen.get(cid)
            if after is not None and int(lm) <= int(after):
                continue
            if now - forbidden.get(cid, 0) < FORBIDDEN_RETRY:
                continue
            parent = str(c["parent_id"]) if c.get("parent_id") else None
            if c.get("type") in (10, 11, 12):
                threads.add(cid)
            label = cname.get(cid) or cid
            targets.append((cid, after, f"{names[gid]} #{label}", gid, parent, False))

    if cfg["triggers"]["dm"] != "off":
        try:
            ensure_owner_dms(cfg, client, store)
        except rest.DiscordError as e:
            stats["errors"].append(f"could not open owner DM: HTTP {e.status}")
        for cid, info in store.read().state["dm_channels"].items():
            stats["channels"] += 1
            if init or cid not in last_seen:
                latest = client.get(f"/channels/{cid}/messages", limit=1) or []
                record[cid] = str(latest[0]["id"]) if latest else "0"
                continue
            targets.append((cid, last_seen[cid], f"DM with {info.get('name') or '?'}",
                            None, None, True))

    if record:
        with store.transaction() as tx:
            for cid, mid in record.items():
                tx.mark_seen(cid, mid)

    for cid, after, label, gid, parent, is_dm in targets:
        try:
            msgs = fetch_after(client, cid, after)
        except rest.DiscordError as e:
            if e.status in (403, 404):
                forbidden[cid] = now
            else:
                stats["errors"].append(f"{label}: HTTP {e.status}")
            continue
        stats["fetched"] += 1
        queued_here = False
        for i, m in enumerate(msgs):
            def history(i=i, m=m, cid=cid):
                size = cfg["history_size"]
                rows = [triggers.compact(x, bot_id) for x in msgs[:i]]
                if size and len(rows) < size:
                    try:
                        older = client.get(f"/channels/{cid}/messages",
                                           before=str(m["id"]), limit=size) or []
                        rows = [triggers.compact(x, bot_id)
                                for x in sorted(older, key=lambda x: int(x["id"]))]
                    except rest.DiscordError:
                        pass
                return rows[-size:] if size else []

            # A channel read for the first time (after None) is old talk,
            # not missed talk: never answer it "late".
            item = triggers.ingest(store, cfg, bot_id, m, channel_name=label, guild_id=gid,
                                   is_dm=is_dm, parent_id=parent, now=now, history=history,
                                   allow_late=after is not None, in_thread=cid in threads)
            if item:
                stats["queued"] += 1
                queued_here = True
                reactions.acknowledge(cfg, client, item)
        if queued_here and cfg["typing"]:
            try:
                client.post(f"/channels/{cid}/typing")
            except rest.DiscordError:
                pass

    with store.transaction() as tx:
        tx.state["forbidden"] = {k: v for k, v in forbidden.items()
                                 if now - v < FORBIDDEN_RETRY}
        tx.state["last_poll"] = now
        tx.state["emojis_at"] = emojis_at
    return stats
