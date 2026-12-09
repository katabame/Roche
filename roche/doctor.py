"""``roche doctor``: check the whole setup and say how to fix each problem.

Prints one line per check, starting with OK, NOTE or PROBLEM.
"""

import os
import stat
import time

from roche import config, daemon, perms, rest
from roche.store import Store

MESSAGE_CONTENT_FLAGS = (1 << 18) | (1 << 19)


def run(cfg, save: bool = False) -> int:
    """Print the checks; with ``save``, keep the problems found in the state
    for the daily report (the hook runs this once a day)."""
    found: list[str] = []
    try:
        return _run(cfg, found)
    finally:
        if save:
            _save(found)


def _save(found: list[str]) -> None:
    from roche import journal

    with Store().transaction() as tx:
        rec = tx.state.setdefault("doctor", {})
        rec.update(at=time.time(), problems=found)
    journal.record("doctor-run", "doctor", problems=len(found))


def _run(cfg, found: list[str]) -> int:
    problems = 0

    def ok(msg):
        print(f"OK: {msg}")

    def note(msg):
        print(f"NOTE: {msg}")

    def problem(msg):
        nonlocal problems
        problems += 1
        found.append(msg)
        print(f"PROBLEM: {msg}")

    ok(f"config {config.config_path()} (mode {cfg.mode}, auth {cfg.auth})")
    if cfg.auth == "token-file":
        try:
            st = os.stat(config.token_path())
            if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                problem(f"{config.token_path()} is readable by others: chmod 600 it")
        except FileNotFoundError:
            problem("no saved token: run `roche connect --token-file <file>`")
            return 1
    try:
        client = rest.Client(rest.make_auth(cfg))
        me = client.get("/users/@me")
    except rest.AuthError as e:
        problem(str(e))
        return 1
    except rest.DiscordError as e:
        if e.status == 401:
            problem("Discord rejects the credential: reset the token and run "
                    "`roche connect` (vault: reconnect with the whole `Bot <token>` value)")
        else:
            problem(f"Discord unreachable: {e}")
        return 1
    ok(f"logged in as {me.get('username')} ({me['id']})")
    if cfg["bot_user_id"] and cfg["bot_user_id"] != str(me["id"]):
        problem("bot_user_id in config is another bot's: run `roche connect`")

    try:
        app = client.get("/applications/@me") or {}
        if int(app.get("flags") or 0) & MESSAGE_CONTENT_FLAGS:
            ok("Message Content intent is on")
        else:
            problem("Message Content intent is off: Developer Portal > Bot > "
                    "MESSAGE CONTENT INTENT, then Save Changes")
    except rest.DiscordError as e:
        note(f"could not read the application ({e.status})")

    if cfg["owner_ids"]:
        ok(f"owners: {', '.join(cfg['owner_ids'])}")
    else:
        problem("no owner_ids: owner DMs are ignored. `roche config set owner_ids <your id>`")

    guilds = client.get("/users/@me/guilds") or []
    if not guilds:
        app_id = cfg["application_id"] or me["id"]
        problem("the bot is in no server: open the invite link from `roche connect` "
                f"(client_id={app_id})")
    else:
        ok(f"in {len(guilds)} server(s): " + ", ".join(g.get("name", "?") for g in guilds[:5]))
        missing = [g for g in cfg["guild_ids"] if g not in {str(x["id"]) for x in guilds}]
        if missing:
            problem(f"guild_ids lists servers the bot is not in: {', '.join(missing)}")

    # Effective permissions: per server, then per trigger channel.
    bot_id = str(me["id"])
    servers = {}  # guild id -> (guild, member, base permissions)
    watched = [g for g in guilds if not cfg["guild_ids"] or str(g["id"]) in cfg["guild_ids"]]
    for g in watched[:10]:
        gid = str(g["id"])
        try:
            guild = client.get(f"/guilds/{gid}")
            member = client.get(f"/guilds/{gid}/members/{bot_id}")
        except rest.DiscordError as e:
            note(f"could not read the permissions in {g.get('name')} (HTTP {e.status})")
            continue
        base = perms.base_permissions(guild, member, bot_id)
        servers[gid] = (guild, member, base)
        lacking = perms.missing(base)
        if lacking:
            problem(f"in {g.get('name')} the bot's role lacks {', '.join(lacking)}: "
                    "Server Settings > Roles > the bot's role, turn them on "
                    "(or invite it again with the link from `roche connect`)")
        else:
            ok(f"in {g.get('name')} the bot may read, post, react and attach files")

    for cid in cfg["trigger_channel_ids"]:
        try:
            ch = client.get(f"/channels/{cid}")
        except rest.DiscordError as e:
            problem(f"trigger channel {cid} is not visible to the bot (HTTP {e.status}): "
                    "give its role View Channel, Send Messages and Read Message History")
            continue
        gid = str(ch.get("guild_id") or "")
        if gid in servers:
            guild, member, base = servers[gid]
            lacking = perms.missing(perms.channel_permissions(base, gid, member, bot_id, ch))
            if lacking:
                problem(f"in #{ch.get('name')} the bot lacks {', '.join(lacking)}: "
                        "allow them for the bot's role in the channel's permissions")
                continue
        ok(f"trigger channel #{ch.get('name')} is visible")

    persona = cfg.persona_path()
    if not persona:
        note("no persona_file set: the worker answers in the Muse's usual voice")
    elif not os.path.exists(persona):
        problem(f"persona_file {persona} does not exist")
    else:
        ok(f"persona {persona}")

    now = time.time()
    snap = Store().read()
    if cfg.mode == "gateway":
        st = daemon.status()
        if daemon.alive_pid():
            if st.get("state") == "ready":
                ok(f"gateway daemon is connected (pid {st.get('pid')})")
            else:
                problem(f"gateway daemon is running but {st.get('state')}: run "
                        "`roche netcheck` and read ~/.roche/daemon.log")
        elif st.get("disabled"):
            problem("gateway daemon was stopped with `roche stop`: run `roche start`")
        elif st.get("state") == "fatal":
            problem(f"gateway daemon stopped: {st.get('fatal')}")
        else:
            problem("gateway daemon is not running: `roche start` "
                    "(the hook restarts it too once registered)")
        from roche import autostart
        if autostart.unit_path().exists():
            a = autostart.state()
            if a["enabled"] == "enabled":
                ok(f"autostart: {autostart.SERVICE} is enabled ({a['active']})")
            else:
                problem(f"autostart unit is installed but {a['enabled']}: "
                        "run `roche autostart install`")
        elif cfg["autostart"]:
            problem("autostart is on but its unit is missing: run `roche autostart install`")
        else:
            note("no autostart: after a VM restart the bot stays offline until the hook "
                 "runs (2-3 min). `roche autostart install` starts it at boot.")
    else:
        last = snap.state.get("last_poll")
        if last and now - last < 3 * cfg["rest_poll_interval"] + 30:
            ok(f"last REST poll {round(now - last)} s ago")
        else:
            problem("no recent REST poll: is the hook registered and enabled?")

    last_tick = (snap.state.get("hook") or {}).get("last_tick")
    if last_tick and now - last_tick < 120:
        ok(f"hook ran {round(now - last_tick)} s ago")
    else:
        problem("the hook has not run in the last 2 minutes: register hooks/discord-wake.sh "
                "(see SETUP.md step 5) and enable it")

    sp = cfg["status_push"]
    if sp["enabled"]:
        from roche import statuspush

        rec = snap.state.get("status_push") or {}
        if not statuspush.read_secret():
            problem("status_push is on but has no secret: `roche status-page --secret-file <file>` "
                    "(the same value as the Worker's PUSH_SECRET)")
        elif rec.get("ok") is False:
            problem(f"the status page could not be sent: {rec.get('error')} "
                    "(see worker/README.md)")
        elif rec.get("ok"):
            ok(f"status page sent {round(now - rec['at'])} s ago")

    stuck = [it for it in snap.queue if it.get("wakes", 0) >= 3]
    if stuck:
        problem(f"{len(stuck)} trigger(s) woke a worker 3+ times without an answer: "
                "check the worker chat follows WORKER.md")
    print("All good." if not problems else f"{problems} problem(s).")
    return 0 if not problems else 1
