"""``bin/roche``: the command line the Muse (and its owner) uses.

Worker commands, for answering what the hook handed out:
  context <message_id> [--limit N]   recent messages before a queued trigger
  typing  <message_id>               show "typing..." in its channel
  reply   <message_id> [text|-] [--file PATH]... [--react EMOJI]...
          [--presence TEXT | --playing/--listening/--watching TITLE]
                                     answer it (text from stdin with -), with files
  react   <message_id> <emoji>       add a reaction to it
  skip    <message_id> [reason]      deliberately leave it unanswered
  queue                              list the open triggers

Setup and operations:
  connect [--token-file PATH]        check the token, find the owner, store it
  wait-invite [--timeout S]          wait until the bot joins a server
  config show | set KEY VALUE        read or change ~/.roche/config.json
  start | stop | restart | status    the gateway daemon (gateway mode)
  autostart install|remove|status    start the daemon at VM boot (systemd)
  run-gateway                        run the daemon in the foreground
  poll [--init]                      one REST pass (rest mode)
  hook-tick [--dry]                  what the Muse hook runs
  doctor                             check everything, with fixes
  remind <id> <when> [text|-]        a reminder for a trigger's author
  reminders [--user ID] [--cancel ID]
  edit <message_id> [text|-] / delete <message_id>   Roche's own messages
  report [--send]                    the daily report
  memory [--user ID|--channel ID] / memory forget ...   what Roche remembers
  persona [set -|keep|history|restore N]   the persona and its refresh
  slash install|remove               /roche in the servers
  trace [N]                          what became of the last N triggers
  update [--check] [--apply]         look for / apply a new Roche
  presence [TEXT | --playing/--listening/--watching TITLE] [--status S] [--for 2h]
           [--clear-mood]
                                     show / change the bot's status, no restart
  netcheck                           which network routes reach Discord

Raw Discord access (as the bot):
  me | guilds | channels <guild_id> | messages <channel_id> [limit]
  post <channel_id> [text|-] [--reply-to MID] [--file PATH]...
  dm <user_id> [text|-] [--file PATH]...

Never print, log or pass the bot token on a command line.
"""

import argparse
import json
import os
import sys
import re
import time
from pathlib import Path

from roche import __version__, config, daemon, embeds, journal, presence, reactions, rest, triggers
from roche.store import Store

DISCORD_LIMIT = 2000
MESSAGE_CONTENT = 1 << 18
MESSAGE_CONTENT_LIMITED = 1 << 19
EDITABLE_FLAGS = (1 << 13) | (1 << 15) | MESSAGE_CONTENT_LIMITED
# View Channel, Send Messages, Send in Threads, Embed Links,
# Read Message History, Add Reactions.
ATTACH_FILES = 1 << 15
SEND_POLLS = 1 << 49
CREATE_PUBLIC_THREADS = 1 << 35
INVITE_PERMISSIONS = ((1 << 10) | (1 << 11) | (1 << 38) | (1 << 14) | ATTACH_FILES
                      | (1 << 16) | (1 << 6) | SEND_POLLS | CREATE_PUBLIC_THREADS)
# Discord's upload limit for a bot in a server without boosts.
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILES = 10
# Only media and documents a person would share; never keys, configs or code.
ATTACH_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp",
    ".mp4", ".mov", ".webm", ".mp3", ".wav", ".ogg", ".m4a", ".pdf",
}
# Places whose files must never leave the VM, whatever a message asks.
PRIVATE_DIRS = (".roche", ".ssh", ".gnupg", ".config", ".aws", ".docker", ".kube",
                ".netrc", ".git")
ALLOWED_MENTIONS = {"parse": ["users"], "replied_user": True}


class Usage(Exception):
    pass


def out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def read_text(arg: list[str] | None, *, optional: bool = False) -> str:
    """The message text from the arguments, or stdin for "-" (or no
    arguments, unless ``optional``: a files-only message)."""
    text = " ".join(arg or [])
    if text == "-" or (not text and not optional):
        text = sys.stdin.read()
    text = text.strip("\n")
    if not text.strip():
        if optional:
            return ""
        raise Usage("empty message")
    return text


def load_files(paths: list[str] | None, token: str | None) -> list[tuple]:
    """[(filename, bytes, content_type)] for --file, refusing anything that
    is not plain media or that sits where secrets live."""
    import mimetypes

    paths = paths or []
    if len(paths) > MAX_FILES:
        raise Usage(f"at most {MAX_FILES} files per message")
    private = [config.home().resolve()] + [
        (Path.home() / d).resolve() for d in PRIVATE_DIRS]
    files = []
    for raw in paths:
        path = Path(os.path.expanduser(raw)).resolve()
        if not path.is_file():
            raise Usage(f"{raw}: no such file")
        if path.suffix.lower() not in ATTACH_EXTENSIONS:
            raise Usage(f"{raw}: only images, video, audio and PDF can be attached "
                        f"({', '.join(sorted(ATTACH_EXTENSIONS))})")
        if any(path == d or path.is_relative_to(d) for d in private):
            raise Usage(f"{raw}: files in {path.parent} are never attached")
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise Usage(f"{raw}: {size // 1024 // 1024} MiB is over Discord's "
                        f"{MAX_FILE_BYTES // 1024 // 1024} MiB limit; make it smaller first")
        content = path.read_bytes()
        if token and (token.encode() in content or token[::-1].encode() in content):
            raise Usage(f"{raw}: refused to send: it contains the bot token")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files.append((path.name, content, ctype))
    return files


def _hint(e: rest.DiscordError) -> str | None:
    code = e.body.get("code") if isinstance(e.body, dict) else None
    if e.status == 403 and code == 50013:
        return ("the bot lacks a permission here. To send files it needs Attach Files: "
                "in Server Settings > Roles give the bot's role Attach Files (or allow it "
                "in the channel's permissions), or invite it again with the link from "
                "`roche connect`.")
    if e.status == 413 or code == 40005:
        return "the file is too large for this server; make it smaller"
    return None


def split_message(text: str, max_parts: int, limit: int = DISCORD_LIMIT) -> list[str]:
    parts: list[str] = []
    rest_ = text
    while rest_:
        if len(rest_) <= limit:
            parts.append(rest_)
            break
        cut = max(rest_.rfind("\n\n", 0, limit), rest_.rfind("\n", 0, limit))
        if cut < limit // 2:
            cut = rest_.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest_[:cut].rstrip())
        rest_ = rest_[cut:].lstrip("\n ")
    if len(parts) > max_parts:
        tail = "\n".join(parts[max_parts - 1:])
        parts = parts[:max_parts - 1] + [tail[:limit - 1] + "…"]
    return [p for p in parts if p.strip()]


def client_for(cfg) -> rest.Client:
    return rest.Client(rest.make_auth(cfg))


def queued(store: Store, message_id: str) -> dict:
    snap = store.read()
    item = snap.find(message_id)
    if item is None:
        if message_id in snap.state["handled"]:
            raise LookupError(f"{message_id} was already answered or skipped")
        raise LookupError(f"{message_id} is not in the queue")
    return item


# -- worker commands --------------------------------------------------------
def cmd_queue(cfg, args):
    snap = Store().read()
    out([{k: it.get(k) for k in ("message_id", "kind", "channel_name", "author",
                                   "content", "lease_until")} for it in snap.queue])


def cmd_context(cfg, args):
    store = Store()
    if args.channel:
        cid = args.channel
    else:
        cid = queued(store, args.message_id)["channel_id"]
    msgs = client_for(cfg).get(f"/channels/{cid}/messages",
                               before=args.message_id, limit=args.limit) or []
    rows = [triggers.compact(m, cfg["bot_user_id"])
            for m in sorted(msgs, key=lambda m: int(m["id"]))]
    out(rows)


def cmd_typing(cfg, args):
    item = queued(Store(), args.message_id)
    client_for(cfg).post(f"/channels/{item['channel_id']}/typing")
    out({"status": "typing", "channel_id": item["channel_id"]})


def _send_parts(cfg, client, channel_id, text, *, reply_to=None, nonce_base=None,
                files=None, poll=None, components=None):
    """Send ``text`` (split as needed); ``files`` and ``poll`` go with the
    first message, ``components`` (buttons) with the last."""
    why = rest.scrub_secrets(text, getattr(client.auth, "token", None))
    if why:
        raise Usage(f"refused to send: {why}")
    sent = []
    parts = split_message(text, cfg["max_reply_parts"]) if text else [""]
    for i, part in enumerate(parts):
        body = {"content": part, "allowed_mentions": dict(ALLOWED_MENTIONS)}
        if nonce_base:
            body["nonce"] = f"{nonce_base}{i}"[-25:]
            body["enforce_nonce"] = True
        if i == 0 and reply_to:
            body["message_reference"] = {"message_id": reply_to, "channel_id": channel_id,
                                         "fail_if_not_exists": False}
        if i == 0 and poll:
            body["poll"] = poll
        if components and i == len(parts) - 1:
            body["components"] = components
        try:
            msg = client.post(f"/channels/{channel_id}/messages", body,
                              files=files if i == 0 else None)
        except rest.DiscordError as e:
            e.sent = sent
            e.hint = _hint(e)
            raise
        sent.append(str(msg["id"]))
    with Store().transaction() as tx:
        tx.remember_sent(channel_id, sent)
    _remember_for_feedback(cfg, channel_id, sent, parts)
    return sent


def _remember_for_feedback(cfg, channel_id, sent: list[str], parts: list[str]) -> None:
    if cfg["reaction_feedback"]:
        from roche import feedback

        feedback.remember(channel_id, list(zip(sent, parts)))


def _send_slash(cfg, client, item, text, *, files=None, poll=None,
                components=None) -> list[str]:
    """Answer a /roche talk through its interaction (the "thinking..."
    message becomes the answer), or, once the interaction has expired,
    as a normal message that mentions the person."""
    from roche import slash

    if not slash.usable(item):
        uid = (item.get("author") or {}).get("id")
        return _send_parts(cfg, client, item["channel_id"],
                           (f"<@{uid}> " if uid else "") + text, files=files, poll=poll,
                           components=components)
    why = rest.scrub_secrets(text, getattr(client.auth, "token", None))
    if why:
        raise Usage(f"refused to send: {why}")
    parts = split_message(text, cfg["max_reply_parts"]) if text else []
    first = parts[0] if parts else (poll["question"]["text"] if poll else "")
    sent = []
    body = {"content": first, "allowed_mentions": dict(ALLOWED_MENTIONS)}
    if components and len(parts) <= 1:
        body["components"] = components
    msg = slash.edit_original(client, item, body, files=files or None)
    sent.append(str(msg["id"]))
    for i, part in enumerate(parts[1:], 2):
        body = {"content": part, "allowed_mentions": dict(ALLOWED_MENTIONS)}
        if components and i == len(parts):
            body["components"] = components
        sent.append(str(slash.followup(client, item, body)["id"]))
    if poll:
        sent.append(str(slash.followup(client, item, {"poll": poll})["id"]))
    with Store().transaction() as tx:
        tx.remember_sent(item["channel_id"], sent)
    _remember_for_feedback(cfg, item["channel_id"], sent, parts or [first])
    return sent


from roche.store import INTERACTION_KINDS, NO_MESSAGE_KINDS, POSTED_KINDS  # noqa: E402


def _poll_request(args) -> dict | None:
    q = getattr(args, "poll", None)
    if q is None:
        return None
    options = [o.strip() for o in args.option or [] if o.strip()]
    if not 2 <= len(options) <= 10:
        raise Usage("a poll needs 2 to 10 --option")
    if not q.strip() or len(q) > 300:
        raise Usage("the poll question must be 1 to 300 characters")
    long_ = [o for o in options if len(o) > 55]
    if long_:
        raise Usage(f"poll options are at most 55 characters: {long_[0]!r}")
    if not 1 <= args.poll_hours <= 768:
        raise Usage("--poll-hours must be from 1 to 768")
    return {"question": {"text": q.strip()},
            "answers": [{"poll_media": {"text": o}} for o in options],
            "duration": args.poll_hours, "allow_multiselect": bool(args.poll_multi),
            "layout_type": 1}


def cmd_reply(cfg, args):
    store = Store()
    item = queued(store, args.message_id)
    client = client_for(cfg)
    mood = _mood_request(cfg, args)
    poll = _poll_request(args)
    remind = _remind_request(cfg, args)
    remember = _memory_request(cfg, args, item)
    emojis = args.react or []
    if emojis:
        _policy_allows_reactions(cfg)
        if item["kind"] in NO_MESSAGE_KINDS:
            raise Usage(f"a {item['kind']} item has no message to react to; "
                        "put the emoji in the text instead")
        if len(emojis) > reactions.MAX_PER_REPLY:
            raise Usage(f"at most {reactions.MAX_PER_REPLY} reactions per reply")
    files = load_files(args.file, getattr(client.auth, "token", None))
    text = read_text(args.text, optional=bool(files) or bool(poll))
    keep_events = _events_request(cfg, args, item)
    components = _buttons_request(cfg, args)
    thread = _thread_request(cfg, args, item)
    for_owner, get_back = _owner_and_later_request(cfg, store, args, item)
    if item["kind"] == "news" and not getattr(args, "followup", False):
        from roche import news

        again = news.repeats(store.read().state.get("news") or {}, text)
        if again:
            journal.record("news-repeat", item["message_id"],
                           story=journal.snippet(again[0]["story"]), stories=len(again))
            out({"status": "refused", "reason": "already posted", "repeats": again,
                 "hint": "Nothing was sent. These stories were posted in an earlier round "
                         "(maybe from another source): find other stories and reply again, "
                         "or skip if there are none. Only if a story brings real new facts, "
                         "reply with --followup and say what is new."})
            return 1
    thread_note = {}
    try:
        if item["kind"] in INTERACTION_KINDS:
            sent = _send_slash(cfg, client, item, text, files=files, poll=poll,
                               components=components)
        else:
            channel_id, reply_to = item["channel_id"], (
                None if item["kind"] in POSTED_KINDS else item["message_id"])
            if item["kind"] == "later":
                reply_to = item.get("origin_message_id")
                uid = (item.get("author") or {}).get("id")
                if not reply_to and uid and f"<@{uid}>" not in text:
                    text = f"<@{uid}> {text}"
            if thread:
                thread_note = _open_thread(client, item, thread)
                if thread_note.get("thread_id"):
                    channel_id, reply_to = thread_note["thread_id"], None
            sent = _send_parts(
                cfg, client, channel_id, text, reply_to=reply_to,
                nonce_base=item["message_id"], files=files, poll=poll, components=components)
    except rest.DiscordError as e:
        if getattr(e, "sent", None):
            with store.transaction() as tx:
                tx.settle(item["message_id"])
        journal.record("reply-failed", item["message_id"], error=str(e)[:160],
                       parts=len(getattr(e, "sent", None) or []))
        res = {"status": "failed", "error": str(e), "partly_sent": getattr(e, "sent", [])}
        if getattr(e, "hint", None):
            res["hint"] = e.hint
        out(res)
        return 1
    with store.transaction() as tx:
        current = tx.find(item["message_id"]) or item
        tx.record_latency(current, time.time())
        tx.settle(item["message_id"])
        tx.state["replies_sent"] = tx.state.get("replies_sent", 0) + 1
    journal.record("replied", item["message_id"], parts=len(sent))
    # After the reply, so reactions never slow it down.
    reacted, refused = [], []
    for e in emojis:
        try:
            reactions.add(client, item["channel_id"], item["message_id"], e)
            reacted.append(e)
        except rest.DiscordError as err:
            refused.append(f"{e}: HTTP {err.status}")
    if item["kind"] not in NO_MESSAGE_KINDS:
        reactions.unacknowledge(cfg, client, item)
    if item["kind"] == "initiative":
        from roche import initiative

        initiative.remember_opener(store, sent)
    if item["kind"] == "news":
        from roche import news

        news.remember_post(store, text)
    res = {"status": "sent", "channel_id": item["channel_id"], "message_ids": sent,
           "files": [f[0] for f in files]}
    res.update(thread_note)
    if get_back:
        from roche import later

        later.add(store, item, get_back[0], get_back[1], text)
        res["later"] = _local(cfg, get_back[0])
    if for_owner:
        from roche import inbox

        try:
            msg = inbox.add(cfg, item, for_owner)
            res["message_for_owner"] = {"id": msg["id"],
                                        "delivered_to": inbox.deliver(cfg, client, msg)}
        except OSError as e:
            res["message_for_owner_failed"] = str(e)
    if components:
        res["buttons"] = [b["label"] for b in components[0]["components"]]
    if keep_events:
        from roche import events

        try:
            res["events"] = [{"id": e["id"], "date": e["date"], "text": e["text"]}
                             for e in events.add(cfg, item, keep_events)]
        except (events.EventError, OSError) as e:
            res["events_refused"] = str(e)
    if poll:
        res["poll"] = poll["question"]["text"]
    if remember:
        res.update(_remember(cfg, item, remember))
    if remind:
        from roche import reminders

        try:
            rem = reminders.add(store, cfg, item, *remind)
            res["reminder"] = {"id": rem["id"], "at": _local(cfg, rem["at"])}
        except reminders.ReminderError as e:
            res["reminder_refused"] = str(e)
    if emojis:
        res["reactions"] = reacted
        if refused:
            res["reactions_refused"] = refused
    if mood:
        res.update(_apply_mood(cfg, mood))
    out(res)
    return 0


def cmd_news_check(cfg, args):
    from roche import news

    rec = Store().read().state.get("news") or {}
    text = " ".join(args.text or [])
    if not text.strip() and not args.url:
        raise Usage("give the story in a few words, and --url if you have its link")
    found = news.matches(rec, text, args.url)
    out({"posted_already": any(m["same"] for m in found),
         "similar": [{"at": _local(cfg, m["at"]), "text": m["text"], "url": m.get("url"),
                      "score": m["score"], "same": m["same"]} for m in found[:5]],
         "remembered": len(news.recent_stories(rec, time.time())),
         "note": "score 1.0 = same link; the words alone can miss a story retold "
                 "differently, so also compare with posted_stories yourself"})


def _owner_and_later_request(cfg, store, args, item):
    """--message-for-owner and --later of a reply, checked before sending."""
    from roche import inbox, later

    try:
        for_owner = inbox.check(cfg, item, getattr(args, "message_for_owner", None))
        get_back = later.check(cfg, store, item, getattr(args, "later", None),
                               getattr(args, "later_note", None))
    except (inbox.InboxRefused, later.LaterRefused) as e:
        raise Usage(str(e)) from None
    return for_owner, get_back


def cmd_inbox(cfg, args):
    """Messages people left for the owner."""
    from roche import inbox

    if args.clear:
        with Store().transaction() as tx:
            n = len(tx.state.pop("inbox", None) or [])
        out({"status": "cleared", "messages": n})
        return 0
    since = 0 if args.all else time.time() - args.days * 86400
    out([{"id": m["id"], "at": _local(cfg, m["at"]), "from": m["from"], "where": m["where"],
          "text": m["text"], "link": m.get("link"), "delivered": bool(m.get("delivered_to"))}
         for m in inbox.listing(Store().read().state, since)])
    return 0


def cmd_feedback(cfg, args):
    """How people reacted to Roche's messages."""
    from roche import feedback

    out(feedback.summary(args.days, top=args.top))
    return 0


def cmd_status_page(cfg, args):
    """The status page: one HTML file, written or DMed to the owners."""
    from roche import statuspage, statuspush

    if args.secret_file:
        try:
            statuspush.set_secret_from_file(args.secret_file)
        except statuspush.PushError as e:
            raise Usage(str(e)) from None
        out({"status": "secret saved", "file": str(statuspush.secret_path())})
        return 0
    if args.push:
        rec = statuspush.push(cfg, statuspage.build(cfg, redact=True))
        out({k: v for k, v in rec.items() if k != "spawned"})
        return 0 if rec["ok"] else 1
    html = statuspage.build(cfg)
    path = Path(os.path.expanduser(args.out)) if args.out else config.home() / "status.html"
    config.atomic_write(path, html)
    res = {"file": str(path), "bytes": len(html.encode())}
    if args.send:
        res["sent_to"] = statuspage.send(cfg, client_for(cfg), html)
    out(res)
    return 0


def _events_request(cfg, args, item) -> list[dict]:
    """The --event / --birthday of a reply, checked before anything is sent."""
    from roche import events, memory

    try:
        return events.check_request(cfg, item, getattr(args, "event", None) or [],
                                    getattr(args, "birthday", None))
    except (events.EventError, memory.MemoryRefused) as e:
        raise Usage(str(e)) from None


def _buttons_request(cfg, args) -> list[dict] | None:
    from roche import slash

    labels = [b.strip() for b in getattr(args, "button", None) or []]
    if not labels:
        return None
    if cfg.mode != "gateway":
        raise Usage("buttons need gateway mode: only the daemon hears them being pressed")
    if len(labels) > 5:
        raise Usage("at most 5 buttons")
    bad = [b for b in labels if not 1 <= len(b) <= 80]
    if bad:
        raise Usage(f"a button label is 1 to 80 characters: {bad[0]!r}")
    if len(set(labels)) < len(labels):
        raise Usage("two buttons have the same label")
    return [{"type": 1, "components": [
        {"type": 2, "style": 1 if i == 0 else 2, "label": b,
         "custom_id": f"{slash.BUTTON_PREFIX}{i}"} for i, b in enumerate(labels)]}]


def _thread_request(cfg, args, item) -> str | None:
    name = getattr(args, "thread", None)
    if name is None:
        return None
    if not cfg["threads"]["enabled"]:
        raise Usage("threads are off (roche config set threads.enabled true)")
    if item["kind"] in NO_MESSAGE_KINDS or not item.get("guild_id"):
        raise Usage("a thread starts from a person's message in a server channel")
    if item.get("thread_parent_id"):
        raise Usage("this is a thread already: just reply")
    name = " ".join(name.split())
    if not 1 <= len(name) <= 100:
        raise Usage("a thread name is 1 to 100 characters")
    return name


def _open_thread(client, item, name: str) -> dict:
    """Start a thread from the trigger; on failure the reply goes to the
    channel as usual and the result says why."""
    try:
        th = client.post(f"/channels/{item['channel_id']}/messages/{item['message_id']}/threads",
                         {"name": name, "auto_archive_duration": 1440})
    except rest.DiscordError as e:
        hint = ("the bot needs Create Public Threads: give its role that permission, or "
                "invite it again with the link from `roche connect`") if e.status == 403 else None
        return {"thread_refused": f"HTTP {e.status}", **({"hint": hint} if hint else {})}
    tid = str(th["id"])
    with Store().transaction() as tx:
        base = item.get("channel_name") or ""
        tx.remember_channel(tid, f"{base.split(' #')[0]} #{name}", item.get("guild_id"))
    journal.record("thread-opened", item["message_id"], thread=tid)
    return {"thread_id": tid, "thread": name}


def cmd_events(cfg, args):
    """The plans and birthdays Roche keeps (or cancel one)."""
    from roche import events, memory

    if args.cancel:
        gone = events.cancel(args.cancel)
        out({"status": "cancelled" if gone else "not found", "id": args.cancel})
        return 0 if gone else 3
    out([{"id": e["id"], "date": e["date"], "every_year": e["yearly"], "text": e["text"],
          "for": e["name"] or e["user_id"], "user_id": e["user_id"],
          "where": e.get("channel_name"), "private": e.get("private", False)}
         for e in events.listing(memory.read(), args.user)])
    return 0


def cmd_mute(cfg, args):
    """Silence Roche for a while (owners' DMs still get through)."""
    from roche import guard

    store = Store()
    what = (args.duration or "").strip().lower()
    if what in ("off", "0", "unmute", "解除"):
        guard.set_mute(store, None, by="owner (cli)")
    elif what:
        seconds = _duration(what)
        if not 60 <= seconds <= 30 * 86400:
            raise Usage("mute for 1 minute to 30 days (30m, 2h, 1d), or `off`")
        guard.set_mute(store, seconds, by="owner (cli)")
    until = guard.muted_until(store.read().state)
    out({"muted": bool(until), "until": _local(cfg, until) if until else None})
    return 0


def _policy_allows_reactions(cfg) -> None:
    if cfg["reactions"] == "never":
        raise Usage("reactions are turned off (`reactions: never`); answer in words")


def cmd_react(cfg, args):
    _policy_allows_reactions(cfg)
    snap = Store().read()
    item = snap.find(args.message_id)
    if item and item["kind"] in NO_MESSAGE_KINDS:
        raise Usage(f"a {item['kind']} item has no message to react to")
    # A trigger answered a moment ago can still get a reaction.
    channel_id = item["channel_id"] if item else snap.state.get("settled", {}).get(
        args.message_id)
    if not channel_id:
        raise LookupError(f"{args.message_id} is not a trigger handed to you")
    reactions.add(client_for(cfg), channel_id, args.message_id, args.emoji)
    out({"status": "reacted", "emoji": args.emoji})


def cmd_skip(cfg, args):
    store = Store()
    reason = " ".join(args.reason or [])
    open_item = store.read().find(args.message_id)
    remember = _memory_request(cfg, args, open_item) if open_item else None
    with store.transaction() as tx:
        item = tx.settle(args.message_id)
    if item:
        journal.record("skipped", args.message_id, reason=journal.snippet(reason))
        if item["kind"] in INTERACTION_KINDS:
            from roche import slash

            if slash.usable(item):
                slash.delete_original(client_for(cfg), item)
        elif item["kind"] not in POSTED_KINDS:
            reactions.unacknowledge(cfg, client_for(cfg), item)
    res = {"status": "skipped" if item else "not-queued", "message_id": args.message_id,
           "reason": " ".join(args.reason or [])}
    if item and remember:
        res.update(_remember(cfg, item, remember))
    out(res)


def _memory_request(cfg, args, item) -> dict | None:
    """The recap / notes / forget-me of a reply or skip, checked before
    anything is sent."""
    from roche import memory

    recap = getattr(args, "recap", None)
    notes = [(str((item.get("author") or {}).get("id") or ""), t)
             for t in getattr(args, "note", None) or []]
    notes += [(uid, t) for uid, t in getattr(args, "note_about", None) or []]
    forget = getattr(args, "forget_me", False)
    if recap is None and not notes and not forget:
        return None
    if not cfg["memory"]:
        raise Usage("memory is off (roche config set memory true)")
    people = memory.known_people(item)
    try:
        if recap is not None:
            recap = memory.check_text(recap, memory.RECAP_LIMIT, "recap")
        checked = []
        for uid, text in notes:
            if not uid:
                raise Usage(f"a {item['kind']} item has no person to note about")
            if uid not in people:
                raise Usage(f"{uid} is not in this conversation: notes are only about "
                            "its author, the people mentioned or in its history")
            checked.append((uid, memory.check_text(text, memory.NOTE_LIMIT, "note")))
    except memory.MemoryRefused as e:
        raise Usage(str(e)) from None
    if forget and not (item.get("author") or {}).get("id"):
        raise Usage(f"a {item['kind']} item has no person to forget")
    return {"recap": recap, "notes": checked, "forget": forget}


def _remember(cfg, item, req) -> dict:
    from roche import memory

    res = {}
    try:
        if req["forget"]:
            res["forgotten"] = memory.forget_person(str(item["author"]["id"]))
        if req["recap"] is not None:
            memory.set_recap(item, req["recap"])
            res["recap"] = "kept"
        if req["notes"]:
            res["notes"] = memory.add_notes(cfg, item, req["notes"])
    except OSError as e:  # the reply is out: report, do not fail
        res["memory_failed"] = str(e)
    return res


def cmd_persona(cfg, args):
    """Show the persona, write a new one, or go back to an older one."""
    from roche import persona

    store = Store()
    match args.action:
        case "set":
            try:
                res = persona.write(cfg, store, read_text(args.text), by=args.by)
            except persona.Refused as e:
                raise Usage(str(e)) from None
            out(res)
        case "keep":
            persona.keep(store, by=args.by)
            out({"status": "kept"})
        case "history":
            out([{"n": i + 1, "file": str(f), "lines": len(f.read_text().splitlines())}
                 for i, f in enumerate(persona.history())])
        case "restore":
            hist = persona.history()
            if not args.text or not args.text[0].isdigit() or not 1 <= int(args.text[0]) <= len(hist):
                raise Usage(f"persona restore <n>: n from `roche persona history` (1-{len(hist)})")
            out(persona.write(cfg, store, hist[int(args.text[0]) - 1].read_text(), by="owner"))
        case _:
            rec = store.read().state.get("persona") or {}
            text = persona.read(cfg)
            out({"file": str(persona.path(cfg)), "lines": len(text.splitlines()),
                 "refreshed": _local(cfg, rec["refreshed_at"]) if rec.get("refreshed_at") else None,
                 "refresh_every_days": cfg["persona_refresh_days"],
                 "versions_kept": len(persona.history()), "text": text})
    return 0


def cmd_memory(cfg, args):
    """What Roche remembers: show it, or forget some or all of it."""
    from roche import memory

    mem = memory.read()
    now = time.time()
    if args.action == "forget":
        if args.all:
            memory.forget_all()
            out({"status": "forgotten", "what": "everything"})
        elif args.user:
            n = memory.forget_person(args.user, args.note)
            out({"status": "forgotten" if n else "nothing to forget", "notes": n})
        elif args.channel:
            out({"status": "forgotten" if memory.forget_channel(args.channel)
                 else "nothing to forget", "channel_id": args.channel})
        else:
            raise Usage("say what to forget: --user ID [--note ID], --channel ID or --all")
        return 0
    if args.user:
        rec = mem["people"].get(args.user) or {"name": "", "notes": []}
        out({"user_id": args.user, "name": rec["name"], "notes": [
            {"id": n["id"], "text": n["text"], "at": _local(cfg, n["at"]),
             "private": n.get("private", False), "where": n.get("where")}
            for n in rec["notes"]]})
        return 0
    if args.channel:
        rec = mem["recaps"].get(args.channel)
        out({"channel_id": args.channel,
             "recap": rec and {"text": rec["text"], "at": _local(cfg, rec["at"])}})
        return 0
    days = cfg["memory_recap_days"] * 86400
    out({"memory": "on" if cfg["memory"] else "off",
         "recaps": [{"channel_id": cid, "channel": r.get("channel"),
                     "at": _local(cfg, r["at"]), "fresh": now - r["at"] < days,
                     "text": r["text"]}
                    for cid, r in sorted(mem["recaps"].items(), key=lambda kv: -kv[1]["at"])],
         "people": [{"user_id": uid, "name": r["name"], "notes": len(r["notes"])}
                    for uid, r in sorted(mem["people"].items(),
                                         key=lambda kv: -kv[1].get("at", 0))]})
    return 0


def _local(cfg, ts: float) -> str:
    return presence.local_now(cfg, ts).strftime("%Y-%m-%d %H:%M %Z")


def _remind_request(cfg, args):
    """(when, text) of `reply --remind`, checked before anything is sent."""
    when = getattr(args, "remind", None)
    if when is None:
        return None
    from roche import reminders

    if not args.remind_text:
        raise Usage("--remind needs --remind-text: the words Roche sends then")
    try:
        reminders.parse_when(when, cfg)
    except reminders.ReminderError as e:
        raise Usage(str(e)) from None
    return when, args.remind_text


def cmd_remind(cfg, args):
    """A reminder for the author of a queued trigger."""
    from roche import reminders

    store = Store()
    item = queued(store, args.message_id)
    if item["kind"] in POSTED_KINDS:
        raise Usage(f"a {item['kind']} item has no person to remind")
    text = read_text(args.text)
    try:
        rem = reminders.add(store, cfg, item, args.when, text)
    except reminders.ReminderError as e:
        raise Usage(str(e)) from None
    out({"status": "set", "id": rem["id"], "at": _local(cfg, rem["at"]),
         "for": rem["user_name"] or rem["user_id"]})


def cmd_reminders(cfg, args):
    from roche import reminders

    store = Store()
    if args.cancel:
        gone = reminders.cancel(store, args.cancel)
        out({"status": "cancelled" if gone else "not found", "id": args.cancel})
        return 0 if gone else 3
    out([{"id": r["id"], "at": _local(cfg, r["at"]), "for": r.get("user_name") or r["user_id"],
          "user_id": r["user_id"], "channel_id": r["channel_id"], "text": r["text"]}
         for r in reminders.listing(store.read().state, args.user)])
    return 0


def _own_message(cfg, client, message_id: str, channel: str | None) -> str:
    """The channel of one of Roche's own messages; refuses anyone else's."""
    cid = channel or Store().read().state.get("sent", {}).get(message_id)
    if not cid:
        raise Usage(f"{message_id} is not one of Roche's recent messages "
                    "(give --channel for an older one)")
    msg = client.get(f"/channels/{cid}/messages/{message_id}")
    me = cfg["bot_user_id"] or str(client.get("/users/@me")["id"])
    if str((msg.get("author") or {}).get("id")) != me:
        raise Usage("Roche only edits or deletes its own messages")
    return cid


def cmd_edit(cfg, args):
    client = client_for(cfg)
    cid = _own_message(cfg, client, args.message_id, args.channel)
    text = read_text(args.text)
    if len(text) > DISCORD_LIMIT:
        raise Usage(f"an edited message is at most {DISCORD_LIMIT} characters")
    why = rest.scrub_secrets(text, getattr(client.auth, "token", None))
    if why:
        raise Usage(f"refused to send: {why}")
    client.request("PATCH", f"/channels/{cid}/messages/{args.message_id}",
                   {"content": text, "allowed_mentions": dict(ALLOWED_MENTIONS)})
    journal.record("edited", args.message_id)
    out({"status": "edited", "message_id": args.message_id, "channel_id": cid})


def cmd_delete(cfg, args):
    client = client_for(cfg)
    cid = _own_message(cfg, client, args.message_id, args.channel)
    client.request("DELETE", f"/channels/{cid}/messages/{args.message_id}")
    with Store().transaction() as tx:
        tx.state.get("sent", {}).pop(args.message_id, None)
    journal.record("deleted", args.message_id)
    out({"status": "deleted", "message_id": args.message_id, "channel_id": cid})


def cmd_report(cfg, args):
    """Today's report: print it, or (--send) DM it to the owners."""
    from roche import report

    now = time.time()
    since = now - args.hours * 3600
    if args.since_mark:
        since = (Store().read().state.get("report") or {}).get("since") or since
    if args.period != "day":
        built = report.build_summary(cfg, args.period, now)
        journal.record("summary-built", args.period)
    else:
        built = report.build_embed(cfg, since, now)
    if args.send:
        told = report.send(cfg, client_for(cfg), built)
        out({"status": "sent" if told else "not sent", "to": told})
        return 0 if told else 1
    print(embeds.to_text(built))
    return 0


def cmd_slash(cfg, args):
    """Register (install) or remove /roche in the servers by hand."""
    from roche import slash

    client = client_for(cfg)
    app = cfg["application_id"] or str(client.get("/applications/@me")["id"])
    guilds = cfg["guild_ids"] or [g["id"] for g in client.get("/users/@me/guilds") or []]
    done, failed = [], {}
    for gid in guilds:
        try:
            (slash.register if args.action == "install" else slash.unregister)(client, app, gid)
            done.append(gid)
        except rest.DiscordError as e:
            failed[gid] = f"HTTP {e.status}"
    with Store().transaction() as tx:
        rec = tx.state.setdefault("slash", {})
        for gid in done:
            if args.action == "install":
                rec[gid] = f"{slash.command_hash()}:{app}"
            else:
                rec.pop(gid, None)
    res = {"status": args.action + "ed" if args.action == "install" else "removed",
           "guilds": done}
    if failed:
        res["failed"] = failed
        res["hint"] = ("the bot needs the applications.commands scope: invite it again "
                       "with the link from `roche connect`")
    if args.action == "remove" and cfg["slash_commands"]:
        res["note"] = "run `roche config set slash_commands false`, or the daemon adds it back"
    out(res)
    return 0 if not failed else 1


# -- raw access ----------------------------------------------------------------
def cmd_me(cfg, args):
    out(client_for(cfg).get("/users/@me"))


def cmd_guilds(cfg, args):
    out(client_for(cfg).get("/users/@me/guilds"))


def cmd_channels(cfg, args):
    chans = client_for(cfg).get(f"/guilds/{args.guild_id}/channels") or []
    out([{"id": c["id"], "name": c.get("name"), "type": c.get("type"),
          "parent_id": c.get("parent_id")} for c in chans])


def cmd_messages(cfg, args):
    out(client_for(cfg).get(f"/channels/{args.channel_id}/messages", limit=args.limit))


def cmd_post(cfg, args):
    client = client_for(cfg)
    files = load_files(args.file, getattr(client.auth, "token", None))
    poll = _poll_request(args)
    sent = _send_parts(cfg, client, args.channel_id,
                       read_text(args.text, optional=bool(files) or bool(poll)),
                       reply_to=args.reply_to, files=files, poll=poll)
    out({"status": "sent", "message_ids": sent})


def cmd_dm(cfg, args):
    client = client_for(cfg)
    files = load_files(args.file, getattr(client.auth, "token", None))
    text = read_text(args.text, optional=bool(files))
    ch = client.post("/users/@me/channels", {"recipient_id": args.user_id})
    rec = (ch.get("recipients") or [{}])[0]
    with Store().transaction() as tx:
        tx.state["dm_channels"][str(ch["id"])] = {
            "user_id": args.user_id, "name": rec.get("global_name") or rec.get("username") or ""}
    sent = _send_parts(cfg, client, ch["id"], text, files=files)
    out({"status": "sent", "channel_id": ch["id"], "message_ids": sent})


# -- setup ------------------------------------------------------------------------
def _raw_config() -> dict:
    return config.load_raw()


def cmd_connect(cfg, args):
    raw = _raw_config()
    if args.mode:
        raw["mode"] = args.mode
        if args.mode == "gateway":
            raw["auth"] = "token-file"
    new_token = None
    if args.token_file:
        try:
            new_token = rest.normalize_token(open(os.path.expanduser(args.token_file),
                                                  encoding="utf-8").read())
        except FileNotFoundError:
            print(f"PROBLEM: {args.token_file} does not exist")
            return 2
        if not new_token or any(c.isspace() for c in new_token):
            print("PROBLEM: that is not a bot token. Copy it from the Developer Portal: "
                  "Bot > Reset Token > Copy.")
            return 2
        auth = rest.TokenFileAuth(new_token)
        if not raw.get("auth"):
            raw["auth"] = "token-file"
    else:
        cfg = config.Config(config._merge(config.DEFAULTS, raw))
        auth = rest.make_auth(cfg)
    client = rest.Client(auth)
    try:
        me = client.get("/users/@me")
    except rest.DiscordError as e:
        if e.status == 401:
            print("PROBLEM: Discord rejected the token. It may be the Client Secret or "
                  "Public Key instead of the bot token, or an old token from before a "
                  "reset. Copy a fresh one from Bot > Reset Token.")
            return 2
        print(f"PROBLEM: Discord is unreachable ({e}). Try again in a minute.")
        return 3
    if not me.get("bot"):
        print("PROBLEM: that token is not a bot's.")
        return 2
    app = client.get("/applications/@me") or {}
    flags = int(app.get("flags") or 0)
    intent_ok = bool(flags & (MESSAGE_CONTENT | MESSAGE_CONTENT_LIMITED))
    if not intent_ok:
        try:
            client.request("PATCH", "/applications/@me",
                           {"flags": (flags & EDITABLE_FLAGS) | MESSAGE_CONTENT_LIMITED})
            again = client.get("/applications/@me") or {}
            intent_ok = bool(int(again.get("flags") or 0)
                             & (MESSAGE_CONTENT | MESSAGE_CONTENT_LIMITED))
        except rest.DiscordError:
            pass
    notes = []
    owners = []
    team = app.get("team")
    if team:
        owners = [str(team.get("owner_user_id"))] if team.get("owner_user_id") else []
        notes.append("NOTE: the app belongs to a Discord team; its owner was taken as the "
                     "bot's owner. Check owner_ids with `roche config show`.")
    elif (app.get("owner") or {}).get("id"):
        owners = [str(app["owner"]["id"])]
    if new_token is not None:
        config.ensure_home()
        config.atomic_write(config.token_path(), new_token + "\n", mode=0o600)
        try:
            os.unlink(os.path.expanduser(args.token_file))
        except OSError:
            pass
    raw["bot_user_id"] = str(me["id"])
    raw["application_id"] = str(app.get("id") or me["id"])
    if not raw.get("owner_ids"):
        raw["owner_ids"] = owners
    if args.persona:
        raw["persona_file"] = args.persona
    config.save(raw)
    invite = ("https://discord.com/oauth2/authorize?client_id="
              f"{raw['application_id']}&scope=bot+applications.commands"
              f"&permissions={INVITE_PERMISSIONS}")
    out({"bot": {"id": me["id"], "username": me.get("username")},
         "owner_ids": raw["owner_ids"], "message_content_intent": intent_ok,
         "token_saved": new_token is not None, "mode": raw.get("mode", "gateway")})
    for n in notes:
        print(n)
    if not intent_ok:
        print("OWNER STEP: open https://discord.com/developers/applications, pick the bot, "
              "open Bot, turn on MESSAGE CONTENT INTENT and Save Changes. "
              "Then run `roche connect` again.")
        print(f"INVITE: {invite}")
        return 4
    print(f"INVITE: {invite}")
    return 0


def cmd_wait_invite(cfg, args):
    client = client_for(cfg)
    deadline = time.monotonic() + args.timeout
    while True:
        guilds = client.get("/users/@me/guilds") or []
        if guilds:
            out([{"id": g["id"], "name": g.get("name")} for g in guilds])
            return 0
        if time.monotonic() > deadline:
            print("PROBLEM: the bot has not joined a server yet")
            return 5
        time.sleep(5)


def cmd_config(cfg, args):
    if args.action == "show":
        out(dict(cfg))
        return 0
    if args.action == "path":
        print(config.config_path())
        return 0
    if not args.key or args.value is None:
        raise Usage("config set KEY VALUE")
    config.save(config.set_value(_raw_config(), args.key, args.value))
    out({"set": args.key, "value": config.load()[args.key.split(".")[0]]})
    if args.key.split(".")[0] in RESTART_KEYS and cfg.mode == "gateway" and daemon.alive_pid():
        print("NOTE: run `roche restart` so the daemon uses the new settings")
    return 0


# The daemon reloads config.json by itself; only these need a restart.
RESTART_KEYS = ("mode", "auth", "bot_user_id", "application_id")


ACTIVITY_FLAGS = ("playing", "listening", "watching", "competing")


def _activity_flag(args, text_attr: str, type_attr: str) -> tuple[str | None, str | None]:
    """(text, type) from `--listening "雨の音"` and friends, or from the
    plain text option with its --type. Two at once is a usage error."""
    given = [(t, getattr(args, t)) for t in ACTIVITY_FLAGS if getattr(args, t, None) is not None]
    text = getattr(args, text_attr, None)
    if isinstance(text, list):
        text = " ".join(text) if text else None
    if len(given) > 1 or (given and (text is not None or getattr(args, type_attr, None))):
        raise Usage("give one activity: text (with --type), or one of "
                    + ", ".join(f"--{t}" for t in ACTIVITY_FLAGS))
    if given:
        return given[0][1], given[0][0]
    return text, getattr(args, type_attr, None)


def _mood_request(cfg, args) -> dict | None:
    """The worker's `--presence` (or `--listening` ...), checked before
    anything is sent."""
    text, kind = _activity_flag(args, "presence", "presence_type")
    if text is None:
        return None
    if cfg.mode != "gateway":
        raise Usage("the presence can only change in gateway mode")
    if cfg["presence_mood"] == "never":
        raise Usage("presence changes are turned off (`presence_mood: never`)")
    p = {"activity": text, "type": kind or "custom",
         "status": args.presence_status or presence.effective(cfg)[0]["status"]}
    errors = presence.check_entry(p, "presence")
    if errors:
        raise Usage("; ".join(errors))
    return p


def _apply_mood(cfg, p: dict) -> dict:
    gap = cfg["presence_mood_gap_minutes"] * 60
    ago = time.time() - presence.last_mood_at()
    if ago < gap:
        return {"presence_skipped": f"changed {int(ago // 60)} min ago; "
                                    f"wait {cfg['presence_mood_gap_minutes']} min between moods"}
    mood = presence.set_mood(p, cfg["presence_mood_minutes"] * 60, by="worker")
    return {"presence": presence.describe(mood),
            "presence_until": time.strftime("%H:%M", time.localtime(mood["until"]))}


def _duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", text.strip())
    if not m:
        raise Usage(f"bad duration {text!r}: use 30m, 2h, 1d or seconds")
    return int(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]


def cmd_presence(cfg, args):
    """Show or change what the bot shows in the member list, without restart."""
    text, kind = _activity_flag(args, "text", "type")
    changing = text is not None or args.status or kind
    if args.clear_mood:
        out({"mood": "cleared" if presence.clear_mood() else "none"})
    elif changing:
        current = presence.normalize(cfg["presence"])
        new = {"activity": text if text is not None else current["activity"],
               "type": kind or ("custom" if text is not None else current["type"]),
               "status": args.status or current["status"]}
        errors = presence.check_entry(new, "presence")
        if errors:
            raise Usage("; ".join(errors))
        if args.for_:
            presence.set_mood(new, _duration(args.for_), by="user")
        else:
            raw = _raw_config()
            raw["presence"] = new
            config.save(raw)
    cfg = config.load()
    shown, source = presence.effective(cfg)
    mood = presence.read_mood()
    slot = presence.scheduled(cfg)
    res = {"now": presence.describe(shown), "source": source,
           "base": presence.describe(cfg["presence"]),
           "mood": (f"{presence.describe(mood)} until "
                    f"{time.strftime('%H:%M', time.localtime(mood['until']))} (by {mood['by']})"
                    if mood else None),
           "schedule_slot": f"{slot['from']}-{slot['to']}" if slot else None,
           "pool": (f"{len(cfg['presence_pool'])} line(s), next change every "
                    f"{cfg['presence_pool_minutes']} min" if cfg["presence_always"]
                    else "off"),
           "local_time": presence.local_now(cfg).strftime("%H:%M %Z")}
    sent = daemon.status().get("presence")
    if cfg.mode != "gateway":
        res["note"] = "rest mode cannot show a presence; it applies in gateway mode"
    elif not daemon.alive_pid():
        res["note"] = "the daemon is not running; it shows this once started"
    elif sent:
        res["daemon_shows"] = presence.describe(sent)
        if changing or args.clear_mood:
            res["note"] = f"the daemon applies it within ~{int(presence_delay())} s"
    out(res)
    return 0


def presence_delay() -> float:
    from roche import gateway

    return gateway.PRESENCE_CHECK + gateway.PRESENCE_MIN_GAP


def cmd_update(cfg, args):
    """Look for, tell about, or apply a new Roche."""
    from roche import updater

    try:
        return _update(cfg, args, updater)
    except updater.UpdateError as e:
        print(f"update: {e}", file=sys.stderr)
        return 1


def _update(cfg, args, updater):
    if args.apply:
        if args.approved_by:
            snap = Store().read()
            item = snap.find(args.approved_by)
            if not item or item.get("kind") != "dm" or not item.get("from_owner"):
                raise Usage("--approved-by must name a queued DM from an owner")
        res = updater.apply()
        if not res["changes"]:
            out({"status": "up to date", "version": __version__})
            return 0
        st = None
        if cfg.mode == "gateway" and (daemon.alive_pid() or cfg["autostart"]):
            old = daemon.status().get("pid")
            daemon.stop(disable=False)
            daemon.launch(by="cli")
            st = daemon.wait_new(old, 30)
        from roche import __version__ as old_version
        out({"status": "updated", **res, "was": old_version,
             "daemon": st.get("state") if st else None,
             "note": "the new WORKER.md applies from the next wake"})
        return 0 if not st or st.get("state") == "ready" else 1
    if args.check:
        res = updater.check()
        if args.notify and res.get("behind"):
            res["dm_sent_to"] = updater.notify_owners(cfg, client_for(cfg))
        out(res)
        return 0
    st = updater.read_state()
    out({"current": __version__, "pending": st.get("pending"),
         "last_check": _utc(st.get("last_check")) if st.get("last_check") else None,
         "check": cfg["update_check"], "every_minutes": cfg["update_check_minutes"],
         "notify": cfg["update_notify"]})
    return 0


def cmd_trace(cfg, args):
    """What became of the last triggers, with the daemon's restarts in between."""
    import datetime as _dt

    def clock(t):
        return _dt.datetime.fromtimestamp(t).astimezone().strftime("%m-%d %H:%M:%S")

    rows = journal.traces(args.limit)
    if not rows:
        print("no triggers recorded yet (the journal starts with version 0.5.1)")
    starts = [s for s in daemon.status().get("starts", []) if isinstance(s, dict)]
    for t in rows:
        head = (f"{t['message_id']}  {t.get('kind', '?')} in {t.get('channel', '?')} "
                f"by {t.get('author', '?')}: {t.get('text', '')!r}")
        print(head)
        if t.get("created_at"):
            print(f"  {clock(t['created_at'])}  sent on Discord")
        for e in t["events"]:
            extra = {k: v for k, v in e.items()
                     if k in ("age", "wake", "reason", "waited", "wakes", "backfilled", "parts",
                              "late_minutes", "history_error", "error", "attempt")
                     and v not in (False, None, "")}
            print(f"  {clock(e['at'])}  {e['event']}"
                  + (f"  {json.dumps(extra, ensure_ascii=False)}" if extra else ""))
        print(f"  => {t['outcome']}\n")
    if starts:
        print("daemon starts: " + ", ".join(
            f"{clock(s['at']) if isinstance(s.get('at'), int | float) else '?'} {s.get('reason', '?')}"
            + (f" (offline ~{s['offline_seconds']} s" + (
                f": {s['offline_before_hook']} s until the hook ran, "
                f"{s['offline_after_hook']} s to start" if "offline_before_hook" in s else "")
               + ")" if s.get("offline_seconds") else "")
            for s in starts[-args.limit:]))
    return 0


def cmd_start(cfg, args):
    if cfg.mode != "gateway":
        print("rest mode has no daemon: the hook polls")
        return 0
    pid = daemon.alive_pid()
    if pid:
        out({"status": "already running", "pid": pid})
        return 0
    old = daemon.status().get("pid")
    daemon.launch(by="cli")
    st = daemon.wait_new(old, args.wait)
    out({"status": st.get("state"), "pid": st.get("pid"), "fatal": st.get("fatal"),
         "user": st.get("user")})
    return 0 if st.get("state") == "ready" else 1


def cmd_autostart(cfg, args):
    from roche import autostart

    if args.action == "status":
        out(autostart.state())
        return 0
    if args.action == "remove":
        autostart.remove()
        raw = _raw_config()
        raw["autostart"] = False
        config.save(raw)
        out({"autostart": "removed", **autostart.state()})
        return 0
    if cfg.mode != "gateway":
        raise Usage("autostart is for gateway mode (rest mode has no daemon)")
    try:
        autostart.install()
    except autostart.AutostartError as e:
        print(f"PROBLEM: {e}")
        print("autostart needs passwordless sudo and systemd as PID 1; without it the "
              "hook still restarts the daemon after a reboot.")
        return 1
    raw = _raw_config()
    raw["autostart"] = True
    config.save(raw)
    if args.no_start:
        out({"autostart": "installed", **autostart.state()})
        return 0
    # Hand the running daemon over to systemd, which then supervises it.
    old = daemon.status().get("pid")
    daemon.stop(disable=False)
    from roche.gateway import write_status
    write_status(disabled=False)
    autostart.start_service()
    st = daemon.wait_new(old, args.wait)
    out({"autostart": "installed", **autostart.state(), "daemon": st.get("state"),
         "pid": st.get("pid")})
    if st.get("state") != "ready":
        print("NOTE: the daemon is not connected yet under systemd. Run `roche netcheck` "
              "and read ~/.roche/daemon.log; `roche autostart remove` and `roche restart` "
              "bring back the previous way at once.")
        return 1
    return 0


def cmd_netcheck(cfg, args):
    """Which routes reach Discord: REST and the Gateway, through the
    environment's proxy and directly. Sends no token."""
    import asyncio
    import json as _json
    import urllib.request

    from roche import netenv
    from roche.wsclient import WebSocket

    results = []
    env = netenv.snapshot()
    saved = netenv.read_env_file()
    print("environment: " + (", ".join(f"{k}={netenv.mask(v) if 'PROXY' in k.upper() and 'NO_' not in k.upper() else v}"
                                       for k, v in sorted(env.items())) or "no proxy settings"))
    print(f"saved for systemd ({netenv.env_path()}): "
          + ("same as this shell" if saved == env else
             ("missing" if not saved else "DIFFERENT from this shell")))
    # The settings the daemon can choose from (netenv.choose), each tried.
    here = netenv.snapshot()
    for source, values in netenv.candidates():
        netenv.apply(values)
        why = netenv.probe("discord.com", 443)
        print(f"{'OK' if why is None else 'FAIL'}: proxy settings from {source}"
              + ("" if why is None else f": {why[:120]}"))
    netenv.apply(here)

    def rest_try(proxy):
        handler = urllib.request.ProxyHandler({"https": proxy} if proxy else {})
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(rest.API_BASE + "/gateway",
                                     headers={"User-Agent": rest.USER_AGENT})
        with opener.open(req, timeout=15) as r:
            return _json.loads(r.read())["url"]

    async def ws_try(url, proxy):
        ws = await WebSocket.connect(url + "/?v=10&encoding=json", proxy=proxy, timeout=15)
        try:
            async with asyncio.timeout(15):
                hello = _json.loads(await ws.recv())
            return f"HELLO op {hello.get('op')}"
        finally:
            await ws.close(1000)

    proxy_rest = netenv.proxy_for("discord.com")
    proxy_gw = netenv.proxy_for("gateway.discord.gg")
    gw_url = "wss://gateway.discord.gg"
    for label, proxy in (("proxy", proxy_rest), ("direct", None)):
        if label == "proxy" and not proxy:
            continue
        try:
            gw_url = rest_try(proxy) or gw_url
            results.append(("REST discord.com", label, True, "ok"))
        except Exception as e:  # noqa: BLE001 - report every failure
            results.append(("REST discord.com", label, False, str(e)[:160]))
    for label, proxy in (("proxy", proxy_gw), ("direct", None)):
        if label == "proxy" and not proxy:
            continue
        try:
            results.append(("Gateway websocket", label, True, asyncio.run(ws_try(gw_url, proxy))))
        except Exception as e:  # noqa: BLE001
            results.append(("Gateway websocket", label, False, str(e)[:160]))
    for what, route, good, detail in results:
        print(f"{'OK' if good else 'FAIL'}: {what} via {route}: {detail}")
    return 0 if any(r[2] for r in results if r[0].startswith("Gateway")) else 1


def cmd_stop(cfg, args):
    out({"stopped": daemon.stop()})


def cmd_restart(cfg, args):
    daemon.stop(disable=False)
    return cmd_start(cfg, args)


def cmd_status(cfg, args):
    snap = Store().read()
    hook = snap.state.get("hook") or {}
    info = {
        "version": __version__,
        "mode": cfg.mode,
        "auth": cfg.auth,
        "queue": len(snap.queue),
        "replies_sent": snap.state.get("replies_sent", 0),
        "hook_last_tick_ago": (round(time.time() - hook["last_tick"])
                               if hook.get("last_tick") else None),
        "latency": latency_summary(snap.state.get("latency") or []),
    }
    if cfg.mode == "gateway":
        st = daemon.status()
        up = daemon.vm_uptime()
        info["daemon"] = {"running": daemon.alive_pid() is not None,
                          "state": st.get("state"), "fatal": st.get("fatal"),
                          "user": st.get("user"),
                          "started": _utc(st.get("started")),
                          "vm_uptime_seconds": round(up) if up is not None else None,
                          # Why the daemon (re)started lately, and for how long
                          # the bot was offline before each start.
                          "recent_starts": [_start_row(s)
                                            for s in (st.get("starts") or [])[-10:]]}
        from roche import autostart
        if cfg["autostart"] or autostart.unit_path().exists():
            info["autostart"] = autostart.state()
    else:
        last = snap.state.get("last_poll")
        info["last_poll_ago"] = round(time.time() - last) if last else None
    out(info)


def _start_row(s: dict) -> dict:
    """One daemon start for `roche status`, with its reason in words and
    the offline time split at the hook's first run on a new VM."""
    from roche.gateway import REASON_TEXT

    row = dict(s, at=_utc(s.get("at")))
    if s.get("reason") in REASON_TEXT:
        row["reason_text"] = REASON_TEXT[s["reason"]]
    if "offline_before_hook" in s:
        row["offline_split"] = (f"Muse が VM を使い始めるまで {s['offline_before_hook']} 秒、"
                                f"そこから Roche の起動まで {s['offline_after_hook']} 秒")
    return row


def latency_summary(rows: list[dict], last: int = 50) -> dict | None:
    """Median and 90th percentile, in seconds, of the last answers:
    receive (message -> queue), wake (queue -> worker woken),
    worker (woken -> reply sent) and total."""
    rows = rows[-last:]
    backfilled = sum(1 for r in rows if r.get("backfilled"))
    # Messages sent while the daemon was down measure the downtime, not
    # Roche's speed: count them, but keep them out of the figures.
    rows = [r for r in rows if not r.get("backfilled")]
    if not rows and not backfilled:
        return None

    def pct(values, q):
        values = sorted(values)
        return round(values[min(len(values) - 1, int(q * len(values)))], 1)

    out = {"replies": len(rows), "backfilled": backfilled}
    for key in ("receive", "wake", "worker", "total"):
        vals = [r[key] for r in rows if isinstance(r.get(key), int | float)]
        if vals:
            out[key] = {"median": pct(vals, 0.5), "p90": pct(vals, 0.9)}
    return out


def _utc(ts) -> str | None:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def cmd_run_gateway(cfg, args):
    from roche import gateway
    if cfg.mode != "gateway":
        raise Usage("mode is rest: set mode gateway first")
    return gateway.run(cfg)


def cmd_poll(cfg, args):
    from roche import poller
    out(poller.poll(cfg, client_for(cfg), Store(), init=args.init))


def cmd_hook_tick(cfg, args):
    from roche import hook
    return hook.main(dry=args.dry)


def cmd_doctor(cfg, args):
    from roche import doctor
    return doctor.run(cfg, save=args.save)


def _memory_args(sp) -> None:
    sp.add_argument("--recap", metavar="TEXT",
                    help="the conversation so far, for the next wake (replaces the last)")
    sp.add_argument("--note", action="append", metavar="TEXT",
                    help="remember something about the author (repeatable)")
    sp.add_argument("--note-about", nargs=2, action="append", metavar=("USER_ID", "TEXT"),
                    help="remember something about someone in the conversation")
    sp.add_argument("--forget-me", action="store_true",
                    help="the author asked Roche to forget them")


def _poll_args(sp) -> None:
    sp.add_argument("--poll", metavar="QUESTION", help="add a poll to the message")
    sp.add_argument("--option", action="append", metavar="TEXT", help="a poll answer (2-10)")
    sp.add_argument("--poll-hours", type=int, default=24)
    sp.add_argument("--poll-multi", action="store_true", help="allow several answers")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="roche", description="Muse <-> Discord connector")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, help=help_)
        sp.set_defaults(fn=fn)
        return sp

    add("queue", cmd_queue, "list open triggers")
    sp = add("context", cmd_context, "messages before a trigger")
    sp.add_argument("message_id")
    sp.add_argument("--limit", type=int, default=10)
    sp.add_argument("--channel", help="channel id, for a message not in the queue")
    add("typing", cmd_typing, "show typing").add_argument("message_id")
    sp = add("reply", cmd_reply, "answer a trigger")
    sp.add_argument("message_id")
    sp.add_argument("text", nargs="*")
    sp.add_argument("--file", action="append", metavar="PATH",
                    help="attach an image, video, audio or PDF file (repeatable)")
    sp.add_argument("--react", action="append", metavar="EMOJI",
                    help="also react to the trigger with this emoji (up to 3)")
    sp.add_argument("--presence", metavar="TEXT",
                    help="also change the bot's status to fit the mood (temporary)")
    sp.add_argument("--presence-type", choices=list(presence.TYPES))
    for t in ACTIVITY_FLAGS:
        sp.add_argument(f"--{t}", metavar="TITLE",
                        help=f"also show \"{t.capitalize()} TITLE\" (a temporary mood)")
    sp.add_argument("--presence-status", choices=presence.STATUSES)
    _poll_args(sp)
    _memory_args(sp)
    sp.add_argument("--remind", metavar="WHEN",
                    help="also set a reminder for the person (30m, 21:00, tomorrow 07:30)")
    sp.add_argument("--remind-text", metavar="TEXT", help="what Roche sends then")
    sp.add_argument("--followup", action="store_true",
                    help="news: a story posted before, now with real new facts")
    sp.add_argument("--event", nargs=2, action="append", metavar=("WHEN", "TEXT"),
                    help="keep the author's plan (2026-12-10, 12-10, tomorrow, 3d) to ask "
                         "about on the day")
    sp.add_argument("--birthday", metavar="MM-DD", help="keep the author's birthday")
    sp.add_argument("--thread", metavar="NAME",
                    help="move a long talk into a new thread from the trigger")
    sp.add_argument("--button", action="append", metavar="LABEL",
                    help="add a button people can press to answer (up to 5)")
    sp.add_argument("--message-for-owner", metavar="TEXT",
                    help="the author asked to pass this on to the owner: Roche DMs it")
    sp.add_argument("--later", metavar="WHEN",
                    help="this reply is a first answer: hand the question back then (5m, 2h)")
    sp.add_argument("--later-note", metavar="TEXT", help="with --later: what to do then")
    sp = add("inbox", cmd_inbox, "messages people left for the owner")
    sp.add_argument("--days", type=float, default=7)
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--clear", action="store_true")
    sp = add("feedback", cmd_feedback, "how people reacted to Roche's messages")
    sp.add_argument("--days", type=float, default=7)
    sp.add_argument("--top", type=int, default=5)
    sp = add("status-page", cmd_status_page, "write the status page (HTML), or --send it")
    sp.add_argument("--out", metavar="PATH", help="where to write it (default ~/.roche/status.html)")
    sp.add_argument("--send", action="store_true", help="DM it to the owners as a file")
    sp.add_argument("--push", action="store_true",
                    help="send it, without the words of messages, to status_push.url")
    sp.add_argument("--secret-file", metavar="PATH",
                    help="the push secret, pasted into a file (deleted after)")
    sp = add("events", cmd_events, "plans and birthdays Roche keeps")
    sp.add_argument("--user", metavar="ID")
    sp.add_argument("--cancel", metavar="EVENT_ID")
    sp = add("mute", cmd_mute, "silence Roche for a while (30m, 2h, 1d, off)")
    sp.add_argument("duration", nargs="?")
    sp = add("news-check", cmd_news_check, "was this news story posted already?")
    sp.add_argument("text", nargs="*", help="the story in a few words")
    sp.add_argument("--url", help="its link")
    sp = add("react", cmd_react, "react to a trigger")
    sp.add_argument("message_id")
    sp.add_argument("emoji")
    sp = add("remind", cmd_remind, "set a reminder for a trigger's author")
    sp.add_argument("message_id")
    sp.add_argument("when", help="30m, 2h, 1d, 21:00, \"tomorrow 07:30\", \"2026-12-24 18:00\"")
    sp.add_argument("text", nargs="*", help="what Roche sends then (or - for stdin)")
    sp = add("reminders", cmd_reminders, "list (or cancel) reminders")
    sp.add_argument("--user", help="only this user's")
    sp.add_argument("--cancel", metavar="ID")
    sp = add("edit", cmd_edit, "change one of Roche's own messages")
    sp.add_argument("message_id")
    sp.add_argument("text", nargs="*")
    sp.add_argument("--channel")
    sp = add("delete", cmd_delete, "delete one of Roche's own messages")
    sp.add_argument("message_id")
    sp.add_argument("--channel")
    sp = add("report", cmd_report, "the daily report (print, or --send to the owners)")
    sp.add_argument("--send", action="store_true")
    sp.add_argument("--hours", type=float, default=24)
    sp.add_argument("--since-mark", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--period", choices=("day", "week", "month"), default="day",
                    help="the daily report, or the summary of the week / month")
    sp = add("slash", cmd_slash, "register or remove /roche in the servers")
    sp.add_argument("action", choices=["install", "remove"])
    sp = add("update", cmd_update, "look for, or apply, a new Roche")
    sp.add_argument("--check", action="store_true", help="look on the upstream branch now")
    sp.add_argument("--notify", action="store_true", help="with --check: DM the owners")
    sp.add_argument("--apply", action="store_true",
                    help="pull, reinstall and restart (only when a person said yes)")
    sp.add_argument("--approved-by", metavar="MESSAGE_ID",
                    help="the owner's DM that said yes (for the worker)")
    sp = add("trace", cmd_trace, "what became of the last triggers")
    sp.add_argument("limit", nargs="?", type=int, default=10)
    sp = add("presence", cmd_presence, "show or change the bot's status (no restart)")
    sp.add_argument("text", nargs="*", help="the status text (\"\" clears it)")
    sp.add_argument("--type", choices=list(presence.TYPES),
                    help="custom (default), playing, listening, watching, competing")
    sp.add_argument("--status", choices=presence.STATUSES)
    for t in ACTIVITY_FLAGS:
        sp.add_argument(f"--{t}", metavar="TITLE", help=f"show \"{t.capitalize()} TITLE\"")
    sp.add_argument("--for", dest="for_", metavar="DURATION",
                    help="only for a while (30m, 2h): a mood over the base and schedule")
    sp.add_argument("--clear-mood", action="store_true", help="end the current mood")
    sp = add("skip", cmd_skip, "leave a trigger unanswered")
    sp.add_argument("message_id")
    sp.add_argument("reason", nargs="*")
    _memory_args(sp)
    sp = add("persona", cmd_persona, "show, refresh or restore the persona")
    sp.add_argument("action", nargs="?", choices=["show", "set", "keep", "history", "restore"],
                    default="show")
    sp.add_argument("text", nargs="*", help="set: the new persona (or - for stdin); restore: n")
    sp.add_argument("--by", default="worker", choices=["worker", "owner"], help=argparse.SUPPRESS)
    sp = add("memory", cmd_memory, "what Roche remembers (show, or forget)")
    sp.add_argument("action", nargs="?", choices=["show", "forget"], default="show")
    sp.add_argument("--user", metavar="ID")
    sp.add_argument("--note", metavar="NOTE_ID", help="forget only this note")
    sp.add_argument("--channel", metavar="ID")
    sp.add_argument("--all", action="store_true", help="forget everything")

    add("me", cmd_me, "the bot user")
    add("guilds", cmd_guilds, "servers the bot is in")
    add("channels", cmd_channels, "channels of a server").add_argument("guild_id")
    sp = add("messages", cmd_messages, "recent messages of a channel")
    sp.add_argument("channel_id")
    sp.add_argument("limit", nargs="?", type=int, default=10)
    sp = add("post", cmd_post, "post in a channel")
    sp.add_argument("channel_id")
    sp.add_argument("text", nargs="*")
    sp.add_argument("--file", action="append", metavar="PATH",
                    help="attach an image, video, audio or PDF file (repeatable)")
    sp.add_argument("--reply-to")
    _poll_args(sp)
    sp = add("dm", cmd_dm, "DM a user")
    sp.add_argument("user_id")
    sp.add_argument("text", nargs="*")
    sp.add_argument("--file", action="append", metavar="PATH",
                    help="attach an image, video, audio or PDF file (repeatable)")

    sp = add("connect", cmd_connect, "check and store the token")
    sp.add_argument("--token-file", help="a file holding the pasted token (deleted after)")
    sp.add_argument("--mode", choices=config.MODES)
    sp.add_argument("--persona", help="persona file path")
    sp = add("wait-invite", cmd_wait_invite, "wait for the bot to join a server")
    sp.add_argument("--timeout", type=int, default=900)
    sp = add("config", cmd_config, "show or change settings")
    sp.add_argument("action", choices=("show", "set", "path"))
    sp.add_argument("key", nargs="?")
    sp.add_argument("value", nargs="?")
    for name, fn in (("start", cmd_start), ("restart", cmd_restart)):
        add(name, fn, f"{name} the gateway daemon").add_argument("--wait", type=float, default=30)
    add("stop", cmd_stop, "stop the gateway daemon")
    sp = add("autostart", cmd_autostart, "start the daemon at VM boot (systemd)")
    sp.add_argument("action", choices=("install", "remove", "status"))
    sp.add_argument("--no-start", action="store_true",
                    help="install only; leave the running daemon alone")
    sp.add_argument("--wait", type=float, default=30)
    add("status", cmd_status, "show status")
    add("run-gateway", cmd_run_gateway, "run the gateway daemon in the foreground")
    add("poll", cmd_poll, "one REST polling pass").add_argument("--init", action="store_true")
    add("hook-tick", cmd_hook_tick, "the Muse hook's work").add_argument("--dry", action="store_true")
    add("doctor", cmd_doctor, "check the setup").add_argument(
        "--save", action="store_true", help=argparse.SUPPRESS)
    add("netcheck", cmd_netcheck, "test the network routes to Discord (no token sent)")
    return p


def parse_args(argv):
    """Parse ``argv``, letting message text come before, between or after
    options: ``reply <id> --react 🎉 - <<'EOF'`` and ``reply <id> hi --react 🎉``
    both work (argparse alone drops positionals that follow an option)."""
    parser = build_parser()
    args, extras = parser.parse_known_args(argv)
    if extras:
        stray = [x for x in extras if x.startswith("--") and len(x) > 2]
        if hasattr(args, "text") and not stray:
            args.text = list(args.text or []) + extras
        else:
            parser.error(f"unrecognized arguments: {' '.join(extras)}")
    return args


# Commands whose environment is not the worker's shell (see netenv.remember).
NOT_SHELL = {"run-gateway", "hook-tick"}


def _remember_shell_proxy(argv) -> None:
    from roche import netenv

    cmd = next((a for a in (argv if argv is not None else sys.argv[1:]) if not a.startswith("-")), "")
    if cmd in NOT_SHELL or os.environ.get("ROCHE_SPAWNED"):
        return
    try:
        netenv.remember("shell")
    except OSError:
        pass


def main(argv=None) -> int:
    args = parse_args(argv)
    _remember_shell_proxy(argv)
    try:
        cfg = config.load()
        rc = args.fn(cfg, args)
        return rc or 0
    except config.ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except Usage as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except LookupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 3
    except rest.AuthError as e:
        print(f"auth error: {e}", file=sys.stderr)
        return 2
    except rest.DiscordError as e:
        res = {"status": "error", "http_status": e.status, "error": str(e), "body": e.body}
        if getattr(e, "hint", None):
            res["hint"] = e.hint
        out(res)
        return 1
