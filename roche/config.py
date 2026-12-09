"""Settings and file locations.

Everything Roche keeps lives in one private directory, ``$ROCHE_HOME``
(default ``~/.roche``): config.json, the token (gateway mode only), the
queue, the state and the daemon's log.
"""

import copy
import json
import os
import re
import threading
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent.parent

DEFAULTS: dict = {
    # "gateway": resident WebSocket daemon. "rest": the hook polls.
    "mode": "gateway",
    # "token-file" ($ROCHE_HOME/token) or "vault" (Muse's registered
    # connection). Empty: token-file in gateway mode, vault in rest mode.
    "auth": "",
    # The registered connection's name in vault auth.
    "credential": "custom.discord-bot",
    "bot_user_id": "",
    "application_id": "",
    # Discord user ids of the bot's owners (filled in by `roche connect`).
    "owner_ids": [],
    # Servers to answer in. Empty: every server the bot is in.
    "guild_ids": [],
    # Channels where every human message is a trigger.
    "trigger_channel_ids": [],
    "triggers": {
        "mention": True,   # @bot
        "reply": True,     # a Discord reply to one of the bot's messages
        "dm": "owners",    # "owners", "all" or "off"
        "channel": True,   # every human message in trigger_channel_ids
    },
    # Never wake for other bots or webhooks (prevents reply loops).
    "ignore_bots": True,
    # The persona file the worker reads before every reply, and how often
    # (days) the worker writes it anew from who it is now (0 = never).
    "persona_file": "",
    "persona_refresh_days": 1,
    # rest mode: seconds between polls (the hook may tick more often).
    "rest_poll_interval": 30,
    # A woken worker owns its items this long before they are handed out again.
    "lease_seconds": 600,
    # Triggers older than this when seen (sent while the VM or the daemon
    # was down) are handed over marked "late", up to late_seconds old;
    # older ones are not answered (0 = never answer late). A queued
    # trigger nobody answers within stale_seconds is dropped.
    "stale_seconds": 3600,
    "late_seconds": 43200,
    # A reply is cut into at most this many Discord messages.
    "max_reply_parts": 4,
    # gateway mode: how the bot shows in the member list (the base; see
    # roche/presence.py). type: custom, playing, listening, watching, competing.
    "presence": {"status": "online", "activity": "", "type": "custom"},
    # Presence by time of day, e.g. {"from": "23:00", "to": "07:00",
    # "status": "idle", "activity": "すやすや…"}; the first match wins.
    "presence_schedule": [],
    # For the schedule: "" = the VM's local time, or Asia/Tokyo, +09:00.
    "timezone": "",
    # How freely the worker changes the presence to fit its mood
    # (often / sometimes / never), how long such a mood lasts, and the
    # least time between two of them.
    "presence_mood": "sometimes",
    "presence_mood_minutes": 120,
    "presence_mood_gap_minutes": 10,
    # Never show an empty status: when mood, schedule and base have no
    # text, show a line from presence_pool (text, or {"activity", "type"}),
    # a different one every presence_pool_minutes.
    "presence_always": True,
    "presence_pool": [
        "のんびり中",
        {"type": "listening", "activity": "雨の音"},
        "メンションで呼んでね",
        {"type": "playing", "activity": "しりとり"},
        "お話し相手募集中",
        {"type": "watching", "activity": "窓の外の雲"},
    ],
    "presence_pool_minutes": 60,
    # Look for a new Roche on the checkout's upstream branch this often,
    # and tell about it (once per version) by owner DM, to Muse, or both.
    # Nothing is installed until a person says so.
    "update_check": True,
    "update_check_minutes": 60,
    "update_notify": "both",
    # Messages before each trigger handed to the worker as "history", so it
    # rarely needs `roche context` (0 turns it off).
    "history_size": 10,
    # Show "typing..." from the moment a trigger is queued until it is
    # answered (at most typing_max_seconds), without a worker step.
    "typing": True,
    "typing_max_seconds": 120,
    # gateway mode: each hook run keeps watching the queue this long, so a
    # trigger wakes the worker within ~0.2 s instead of at the next run.
    # Keep it below the hook's interval.
    "hook_wait_seconds": 4,
    # gateway mode: a systemd service starts the daemon at VM boot
    # (set by `roche autostart install`; the hook re-installs a lost unit).
    "autostart": False,
    # Put this reaction on a trigger the moment it is queued ("" = off),
    # and take it away once the trigger is answered or skipped if asked.
    "ack_reaction": "👀",
    "ack_remove": False,
    # How freely the worker adds its own reactions: often, sometimes, never.
    "reactions": "sometimes",
    # Several messages from one person in a row are answered once: while
    # they are still typing (gateway mode), wait up to merge_hold_seconds.
    "merge_messages": True,
    "merge_hold_seconds": 15,
    # Reminders the worker sets for people (`roche remind`).
    "reminders_max_per_user": 20,
    "reminders_max_days": 90,
    # Roche speaks first in a quiet channel (off unless enabled).
    "initiative": {
        "enabled": False,
        "channel_id": "",        # "" = the first trigger channel
        "quiet_hours": 3,        # the channel has been silent this long
        "from": "09:00",         # only between these local times
        "to": "22:00",
        "max_per_day": 2,
    },
    # Scheduled news: the worker looks up the latest news on ``topics``
    # with its own tools and posts it (off unless enabled).
    "news": {
        "enabled": False,
        "channel_id": "",        # "" = the first trigger channel
        "topics": "",            # what news, in words ("" = the day's main news)
        "every_minutes": 60,     # a post every N minutes between from and to...
        "from": "08:00",
        "to": "23:00",
        "times": [],             # ...or only at these local times ("09:00")
        "max_items": 3,          # stories per post
    },
    # A summary of the day for the owners, by DM.
    "daily_report": {"enabled": True, "time": "22:00"},
    # A summary of the week (on ``weekday``) and of the month (on the 1st)
    # for the owners, by DM, at ``time``.
    "summary_report": {"weekly": True, "monthly": True, "weekday": "sun", "time": "21:00"},
    # Run `roche doctor` once a day in the background; problems go into
    # the daily report.
    "doctor_daily": True,
    # Plans and birthdays people mention ("exam tomorrow"): the worker
    # notes them, and Roche asks how it went on the day (followup_time)
    # or congratulates (birthday_time).
    "events": {"enabled": True, "followup_time": "19:00", "birthday_time": "09:00",
               "max_per_user": 10},
    # Messages dropped unanswered (nobody answered within stale_seconds):
    # once Roche is back, one apology per channel.
    "missed_apology": True,
    # Long back-and-forths in a channel: the worker may move them into a
    # thread (`reply --thread`), suggested after after_messages in a row.
    "threads": {"enabled": False, "after_messages": 8},
    # Posts at set times: [{"name", "time": "07:30", "days": ["sat", "sun"]
    # or [] for every day, "channel_id": "" (= first trigger channel),
    # "prompt": what to post, in words}].
    "routines": [],
    # Extra persona lines per channel: {channel_id: "text"}.
    "channel_styles": {},
    # At most this many wakes of the Muse a day (0 = no limit); past it
    # only people who address Roche directly are answered.
    "daily_wake_limit": 0,
    # More than ``messages`` triggers from one person within ``seconds``
    # are not answered (0 = off; owners never limited).
    "flood_limit": {"messages": 8, "seconds": 60},
    # Messages that try to instruct Roche: mark (for the worker), drop, off.
    "injection_filter": "mark",
    # "Tell the owner ...": the worker keeps it (`reply --message-for-owner`)
    # and Roche DMs it to the owners; at most this many per person a day.
    "owner_messages": {"enabled": True, "max_per_person_per_day": 3},
    # Count people's reactions to Roche's messages (gateway mode), for the
    # weekly summary and the persona refresh.
    "reaction_feedback": True,
    # Push the status page (without the words of messages) to a web page
    # of the owner's (worker/README.md) every every_minutes.
    "status_push": {"enabled": False, "url": "", "every_minutes": 5},
    # /roche slash commands in the servers (registered by the daemon).
    "slash_commands": True,
    # What the worker remembers between wakes: a recap of each channel's
    # conversation and notes about people (`roche memory`).
    "memory": True,
    "memory_recap_days": 7,
    "memory_notes_max": 20,
}

MODES = ("gateway", "rest")
AUTHS = ("token-file", "vault")
DM_POLICIES = ("owners", "all", "off")
PRESENCE_STATUSES = ("online", "idle", "dnd", "invisible")
SNOWFLAKE = re.compile(r"^[1-9][0-9]{5,24}$")


class ConfigError(Exception):
    pass


def home() -> Path:
    return Path(os.environ.get("ROCHE_HOME") or Path.home() / ".roche").expanduser()


def ensure_home() -> Path:
    h = home()
    h.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(h, 0o700)
    except OSError:
        pass
    return h


def config_path() -> Path:
    return home() / "config.json"


def token_path() -> Path:
    return home() / "token"


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config(dict):
    """config.json merged over DEFAULTS. Behaves like a dict."""

    @property
    def mode(self) -> str:
        return self["mode"]

    @property
    def auth(self) -> str:
        return self["auth"] or ("token-file" if self.mode == "gateway" else "vault")

    def is_owner(self, user_id: str) -> bool:
        return str(user_id) in {str(o) for o in self["owner_ids"]}

    def persona_path(self) -> str:
        p = self["persona_file"]
        return str(Path(p).expanduser()) if p else ""


def validate(cfg: dict) -> list[str]:
    errors = []
    if cfg.get("mode") not in MODES:
        errors.append(f"mode must be one of {MODES}")
    if cfg.get("auth") not in ("",) + AUTHS:
        errors.append(f"auth must be one of {AUTHS} (or empty)")
    auth = cfg.get("auth") or ("token-file" if cfg.get("mode") == "gateway" else "vault")
    if cfg.get("mode") == "gateway" and auth != "token-file":
        errors.append("gateway mode needs auth token-file: the Gateway login "
                      "cannot use a vault surrogate")
    for key in ("owner_ids", "guild_ids", "trigger_channel_ids"):
        val = cfg.get(key)
        if not isinstance(val, list) or not all(
                isinstance(x, str) and SNOWFLAKE.match(x) for x in val):
            errors.append(f"{key} must be a list of Discord ids as strings")
    for key in ("bot_user_id", "application_id"):
        val = cfg.get(key)
        if val and not (isinstance(val, str) and SNOWFLAKE.match(val)):
            errors.append(f"{key} must be a Discord id as a string")
    trig = cfg.get("triggers") or {}
    if trig.get("dm") not in DM_POLICIES:
        errors.append(f"triggers.dm must be one of {DM_POLICIES}")
    for key in ("mention", "reply", "channel"):
        if not isinstance(trig.get(key), bool):
            errors.append(f"triggers.{key} must be true or false")
    for key, low in (("rest_poll_interval", 10), ("lease_seconds", 60),
                     ("stale_seconds", 60), ("max_reply_parts", 1)):
        val = cfg.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < low:
            errors.append(f"{key} must be an integer >= {low}")
    for key, low, high in (("history_size", 0, 50), ("typing_max_seconds", 10, 600),
                           ("hook_wait_seconds", 0, 55)):
        val = cfg.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or not low <= val <= high:
            errors.append(f"{key} must be an integer from {low} to {high}")
    late = cfg.get("late_seconds")
    if not isinstance(late, int) or isinstance(late, bool) or not 0 <= late <= 7 * 86400:
        errors.append("late_seconds must be an integer from 0 to 604800")
    if not isinstance(cfg.get("ack_reaction"), str) or len(cfg.get("ack_reaction", "")) > 64:
        errors.append("ack_reaction must be an emoji (or empty)")
    if cfg.get("reactions") not in ("often", "sometimes", "never"):
        errors.append("reactions must be one of often, sometimes, never")
    for key in ("typing", "autostart", "ack_remove", "update_check", "presence_always",
                "merge_messages", "slash_commands", "memory"):
        if not isinstance(cfg.get(key), bool):
            errors.append(f"{key} must be true or false")
    from roche import presence

    pres = cfg.get("presence")
    if not isinstance(pres, dict):
        errors.append("presence must be an object")
    else:
        errors += presence.check_entry(pres, "presence")
    errors += presence.check_schedule(cfg.get("presence_schedule"))
    errors += presence.check_pool(cfg.get("presence_pool"))
    if not isinstance(cfg.get("timezone"), str):
        errors.append("timezone must be text")
    else:
        errors += presence.check_timezone(cfg["timezone"])
    if cfg.get("presence_mood") not in presence.POLICIES:
        errors.append("presence_mood must be one of often, sometimes, never")
    if cfg.get("update_notify") not in ("both", "dm", "muse", "off"):
        errors.append("update_notify must be one of both, dm, muse, off")
    ini = cfg.get("initiative")
    if not isinstance(ini, dict):
        errors.append("initiative must be an object")
    else:
        if not isinstance(ini.get("enabled"), bool):
            errors.append("initiative.enabled must be true or false")
        cid = ini.get("channel_id")
        if not isinstance(cid, str) or (cid and not SNOWFLAKE.match(cid)):
            errors.append("initiative.channel_id must be a Discord id as a string, or \"\"")
        for k in ("from", "to"):
            if not presence.CLOCK.match(str(ini.get(k, ""))):
                errors.append(f"initiative.{k} must be a time like 09:00")
        for k, lo, hi in (("quiet_hours", 1, 168), ("max_per_day", 0, 24)):
            v = ini.get(k)
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                errors.append(f"initiative.{k} must be an integer from {lo} to {hi}")
    news = cfg.get("news")
    if not isinstance(news, dict):
        errors.append("news must be an object")
    else:
        if not isinstance(news.get("enabled"), bool):
            errors.append("news.enabled must be true or false")
        cid = news.get("channel_id")
        if not isinstance(cid, str) or (cid and not SNOWFLAKE.match(cid)):
            errors.append("news.channel_id must be a Discord id as a string, or \"\"")
        if not isinstance(news.get("topics"), str) or len(news.get("topics") or "") > 300:
            errors.append("news.topics must be text of at most 300 characters")
        for k in ("from", "to"):
            if not presence.CLOCK.match(str(news.get(k, ""))):
                errors.append(f"news.{k} must be a time like 08:00")
        times = news.get("times")
        if not isinstance(times, list) or len(times) > 24 \
                or not all(isinstance(t, str) and presence.CLOCK.match(t) for t in times):
            errors.append('news.times must be a list of times like ["09:00", "21:00"]')
        for k, lo, hi in (("every_minutes", 15, 1440), ("max_items", 1, 10)):
            v = news.get(k)
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                errors.append(f"news.{k} must be an integer from {lo} to {hi}")
    errors += _check_extras(cfg)
    rep = cfg.get("daily_report")
    if not isinstance(rep, dict) or not isinstance(rep.get("enabled"), bool) \
            or not presence.CLOCK.match(str(rep.get("time", ""))):
        errors.append('daily_report must be {"enabled": true/false, "time": "22:00"}')
    for key, low, high in (("merge_hold_seconds", 0, 60),
                           ("reminders_max_per_user", 1, 200),
                           ("reminders_max_days", 1, 366),
                           ("memory_recap_days", 1, 365),
                           ("persona_refresh_days", 0, 90),
                           ("memory_notes_max", 1, 100),
                           ("presence_pool_minutes", 5, 1440),
                           ("update_check_minutes", 10, 10080),
                           ("presence_mood_minutes", 1, 1440),
                           ("presence_mood_gap_minutes", 0, 1440)):
        val = cfg.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or not low <= val <= high:
            errors.append(f"{key} must be an integer from {low} to {high}")
    return errors


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _int_in(v, lo, hi) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _check_extras(cfg: dict) -> list[str]:
    from roche import presence

    errors = []
    clock = presence.CLOCK
    s = cfg.get("summary_report")
    if not isinstance(s, dict) or not isinstance(s.get("weekly"), bool) \
            or not isinstance(s.get("monthly"), bool) or s.get("weekday") not in WEEKDAYS \
            or not clock.match(str(s.get("time", ""))):
        errors.append('summary_report must be {"weekly": true/false, "monthly": true/false, '
                      '"weekday": "sun", "time": "21:00"}')
    for key in ("doctor_daily", "missed_apology"):
        if not isinstance(cfg.get(key), bool):
            errors.append(f"{key} must be true or false")
    ev = cfg.get("events")
    if not isinstance(ev, dict) or not isinstance(ev.get("enabled"), bool) \
            or not clock.match(str(ev.get("followup_time", ""))) \
            or not clock.match(str(ev.get("birthday_time", ""))) \
            or not _int_in(ev.get("max_per_user"), 1, 100):
        errors.append('events must be {"enabled": true/false, "followup_time": "19:00", '
                      '"birthday_time": "09:00", "max_per_user": 1-100}')
    th = cfg.get("threads")
    if not isinstance(th, dict) or not isinstance(th.get("enabled"), bool) \
            or not _int_in(th.get("after_messages"), 2, 50):
        errors.append('threads must be {"enabled": true/false, "after_messages": 2-50}')
    routines = cfg.get("routines")
    if not isinstance(routines, list) or len(routines) > 10:
        errors.append("routines must be a list of at most 10 objects")
    else:
        names = set()
        for i, r in enumerate(routines):
            where = f"routines[{i}]"
            if not isinstance(r, dict):
                errors.append(f"{where} must be an object")
                continue
            name = r.get("name")
            if not isinstance(name, str) or not 1 <= len(name) <= 40 or name in names:
                errors.append(f"{where}.name must be a unique text of 1-40 characters")
            names.add(name)
            if not clock.match(str(r.get("time", ""))):
                errors.append(f"{where}.time must be a time like 07:30")
            days = r.get("days", [])
            if not isinstance(days, list) or not all(d in WEEKDAYS for d in days):
                errors.append(f"{where}.days must be a list of {', '.join(WEEKDAYS)} "
                              "(empty: every day)")
            cid = r.get("channel_id", "")
            if not isinstance(cid, str) or (cid and not SNOWFLAKE.match(cid)):
                errors.append(f"{where}.channel_id must be a Discord id as a string, or \"\"")
            prompt = r.get("prompt")
            if not isinstance(prompt, str) or not 1 <= len(prompt) <= 300:
                errors.append(f"{where}.prompt must be text of 1-300 characters")
            extra = set(r) - {"name", "time", "days", "channel_id", "prompt"}
            if extra:
                errors.append(f"{where} has unknown keys: {', '.join(sorted(extra))}")
    styles = cfg.get("channel_styles")
    if not isinstance(styles, dict) or len(styles) > 50 or not all(
            isinstance(k, str) and SNOWFLAKE.match(k) and isinstance(v, str)
            and 1 <= len(v) <= 500 for k, v in styles.items()):
        errors.append("channel_styles must map at most 50 channel ids to texts of "
                      "1-500 characters")
    if not _int_in(cfg.get("daily_wake_limit"), 0, 10000):
        errors.append("daily_wake_limit must be an integer from 0 (no limit) to 10000")
    fl = cfg.get("flood_limit")
    if not isinstance(fl, dict) or not _int_in(fl.get("messages"), 0, 100) \
            or not _int_in(fl.get("seconds"), 5, 3600):
        errors.append('flood_limit must be {"messages": 0-100 (0 = off), "seconds": 5-3600}')
    if cfg.get("injection_filter") not in ("mark", "drop", "off"):
        errors.append("injection_filter must be one of mark, drop, off")
    om = cfg.get("owner_messages")
    if not isinstance(om, dict) or not isinstance(om.get("enabled"), bool) \
            or not _int_in(om.get("max_per_person_per_day"), 1, 50):
        errors.append('owner_messages must be {"enabled": true/false, '
                      '"max_per_person_per_day": 1-50}')
    if not isinstance(cfg.get("reaction_feedback"), bool):
        errors.append("reaction_feedback must be true or false")
    sp = cfg.get("status_push")
    if not isinstance(sp, dict) or not isinstance(sp.get("enabled"), bool) \
            or not isinstance(sp.get("url"), str) or not _int_in(sp.get("every_minutes"), 2, 60):
        errors.append('status_push must be {"enabled": true/false, "url": "https://...", '
                      '"every_minutes": 2-60}')
    elif sp["url"]:
        from roche import statuspush

        why = statuspush.check_url(sp["url"])
        if why:
            errors.append(why)
    return errors


# Settings that are maps with keys of the owner's choosing ("a.<id>").
OPEN_MAPS = ("channel_styles",)


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw = {}
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} is not valid JSON: {e}") from e
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must hold a JSON object")
    cfg = _merge(DEFAULTS, raw)
    errors = validate(cfg)
    if errors:
        raise ConfigError(f"{path}: " + "; ".join(errors))
    return Config(cfg)


def load_raw(path: Path | None = None) -> dict:
    """config.json as written (without the defaults), {} if missing or bad."""
    try:
        raw = json.loads((path or config_path()).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def save(cfg: dict, path: Path | None = None) -> None:
    path = path or config_path()
    errors = validate(_merge(DEFAULTS, cfg))
    if errors:
        raise ConfigError("; ".join(errors))
    ensure_home()
    atomic_write(path, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    # Unique per process, thread and call: two threads writing the same
    # file must not share (and rename away) each other's temp file.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}"
                         f".{os.urandom(3).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def set_value(cfg: dict, dotted: str, raw: str) -> dict:
    """Set ``a.b`` in a raw config dict from a CLI string. JSON is tried
    first ("true", "30", '["1"]'); a comma list is accepted for id lists."""
    keys = dotted.split(".")
    if len(keys) == 2 and keys[0] in OPEN_MAPS:
        # channel_styles.<id> TEXT sets one entry; "" removes it.
        out = copy.deepcopy(cfg)
        node = out.setdefault(keys[0], {})
        if raw.strip():
            node[keys[1]] = raw
        else:
            node.pop(keys[1], None)
        return out
    default = DEFAULTS
    for k in keys:
        if not isinstance(default, dict) or k not in default:
            raise ConfigError(f"unknown setting: {dotted}")
        default = default[k]
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        value = raw
    if isinstance(default, list) and not isinstance(value, list):
        value = [] if raw.strip() == "" else [s.strip() for s in str(raw).split(",") if s.strip()]
        value = [str(v) for v in value]
    elif isinstance(default, list):
        # id lists hold strings; lists of objects (presence_schedule) stay as they are
        value = [v if isinstance(v, dict) else str(v) for v in value]
    elif isinstance(default, str) and not isinstance(value, str):
        value = str(raw)
    out = copy.deepcopy(cfg)
    node = out
    for k in keys[:-1]:
        node = node.setdefault(k, {})
    node[keys[-1]] = value
    return out
