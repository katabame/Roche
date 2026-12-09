"""/roche-config: the owners change Roche's settings from Discord.

/roche-config show                  the settings below and the status
/roche-config set <setting> <value> change one
/roche-config reset <setting>       back to the default
/roche-config presence [text] [type] [status] [for] [clear]
/roche-config mute [for] [off]      silence Roche for a while
/roche-config style [text]          extra persona lines for this channel
/roche-config page                  the status page, as an HTML file

Only users in ``owner_ids`` may use it (Discord also shows it only to
server admins by default), every answer is visible to them alone, and
only the settings in ``SETTINGS`` can be changed: never the token, the
mode, the owners, the servers or anything that would let a Discord user
take Roche over. The daemon notices the changed config.json by itself.
"""
import copy
import re
import time

from roche import config, embeds, journal, presence

# (setting, label shown in Discord's suggestions while the owner types).
SETTINGS = [
    ("reactions", "Muse のリアクションの頻度（often / sometimes / never）"),
    ("presence_mood", "気分でステータスを変える頻度（often / sometimes / never）"),
    ("ack_reaction", "受け取りの印のリアクション（空で無し）"),
    ("merge_messages", "連投をまとめて返信（true / false）"),
    ("merge_hold_seconds", "連投待機：入力中の相手を待つ最長秒数（0〜60）"),
    ("memory", "会話の流れと人のメモを覚える（true / false）"),
    ("memory_recap_days", "会話の要約を覚えておく日数"),
    ("persona_refresh_days", "ペルソナを書き直す間隔（日、0で書き直さない）"),
    ("history_size", "一緒に渡す直前の発言数（0〜50）"),
    ("typing", "返信までの「入力中…」表示（true / false）"),
    ("triggers.dm", "DM に答える相手（owners / all / off）"),
    ("triggers.channel", "専用チャンネルの発言すべてに反応（true / false）"),
    ("trigger_channel_ids", "専用チャンネル（ID をカンマ区切り）"),
    ("initiative.enabled", "自分から話しかける（true / false）"),
    ("initiative.channel_id", "話しかけるチャンネル（空で専用チャンネル）"),
    ("initiative.quiet_hours", "何時間静かなら話しかけるか"),
    ("initiative.max_per_day", "話しかける1日の上限"),
    ("initiative.from", "話しかけてよい時刻の始まり（09:00）"),
    ("initiative.to", "話しかけてよい時刻の終わり（22:00）"),
    ("news.enabled", "ニュースの定期投稿（true / false）"),
    ("news.channel_id", "ニュースを投稿するチャンネル（空で専用チャンネル）"),
    ("news.topics", "どんなニュースか（言葉で。空でその日の主なニュース）"),
    ("news.every_minutes", "ニュースの間隔（分、15〜1440）"),
    ("news.times", "ニュースの時刻（09:00,21:00 のようにカンマ区切り。空なら間隔で）"),
    ("news.from", "ニュースを投稿する時間帯の始まり（08:00）"),
    ("news.to", "ニュースを投稿する時間帯の終わり（23:00）"),
    ("news.max_items", "1回に紹介するニュースの数（1〜10）"),
    ("daily_report.enabled", "日報の DM（true / false）"),
    ("daily_report.time", "日報の時刻（22:00）"),
    ("presence_always", "いつも何かステータスを出す（true / false）"),
    ("presence_pool_minutes", "ステータスを入れ替える間隔（分）"),
    ("presence_mood_minutes", "気分のステータスが続く時間（分）"),
    ("timezone", "タイムゾーン（Asia/Tokyo など）"),
    ("update_notify", "更新の知らせ先（both / dm / muse / off）"),
    ("reminders_max_per_user", "1人あたりのリマインダー上限"),
    ("events.enabled", "予定・誕生日を覚えて当日に声をかける（true / false）"),
    ("events.followup_time", "予定の日に様子を聞く時刻（19:00）"),
    ("events.birthday_time", "誕生日を祝う時刻（09:00）"),
    ("events.max_per_user", "1人あたり覚えておく予定の数"),
    ("missed_apology", "返事できなかった発言に後でお詫びする（true / false）"),
    ("threads.enabled", "長い会話をスレッドに移す（true / false）"),
    ("threads.after_messages", "何往復続いたらスレッドを勧めるか（2〜50）"),
    ("daily_wake_limit", "1日に Muse を起こす回数の上限（0で無制限）"),
    ("flood_limit.messages", "連投対策：この件数を超えたら応えない（0で無効）"),
    ("flood_limit.seconds", "連投対策：数える時間（秒）"),
    ("injection_filter", "指示らしき発言の扱い（mark / drop / off）"),
    ("summary_report.weekly", "週報の DM（true / false）"),
    ("summary_report.monthly", "月報の DM（毎月1日、true / false）"),
    ("summary_report.weekday", "週報の曜日（mon〜sun）"),
    ("summary_report.time", "週報・月報の時刻（21:00）"),
    ("doctor_daily", "毎日の自動点検（true / false）"),
    ("owner_messages.enabled", "持ち主への伝言を預かる（true / false）"),
    ("owner_messages.max_per_person_per_day", "1人が1日に残せる伝言の数"),
    ("reaction_feedback", "Roche の発言へのリアクションを数える（true / false）"),
    ("status_push.enabled", "状況ページを Web に送る（true / false）"),
    ("status_push.every_minutes", "状況ページを送る間隔（分、2〜60）"),
]
SETTING_NAMES = [k for k, _ in SETTINGS]
VALUE_LIMIT = 300

COMMAND = {
    "name": "roche-config",
    "description": "Roche の設定を変える（持ち主だけ）",
    "type": 1,
    "dm_permission": False,
    "default_member_permissions": "0",  # shown to admins; the owner check is ours
    "options": [
        {"type": 1, "name": "show", "description": "今の設定を見る"},
        {"type": 1, "name": "set", "description": "設定を変える", "options": [
            {"type": 3, "name": "setting", "description": "変える設定（入力すると候補が出ます）",
             "required": True, "autocomplete": True},
            {"type": 3, "name": "value", "description": "新しい値", "required": True,
             "max_length": VALUE_LIMIT}]},
        {"type": 1, "name": "reset", "description": "設定を既定に戻す", "options": [
            {"type": 3, "name": "setting", "description": "戻す設定（入力すると候補が出ます）",
             "required": True, "autocomplete": True}]},
        {"type": 1, "name": "presence", "description": "ステータスを変える", "options": [
            {"type": 3, "name": "text", "description": "表示する言葉（空で消す）",
             "max_length": 128},
            {"type": 3, "name": "type", "description": "種類", "choices": [
                {"name": "カスタム", "value": "custom"},
                {"name": "プレイ中", "value": "playing"},
                {"name": "聴いています", "value": "listening"},
                {"name": "視聴中", "value": "watching"},
                {"name": "参加中", "value": "competing"}]},
            {"type": 3, "name": "status", "description": "オンライン状態", "choices": [
                {"name": s, "value": s} for s in presence.STATUSES]},
            {"type": 3, "name": "for", "description": "この時間だけ（30m、2h、1d）。無しならずっと",
             "max_length": 10},
            {"type": 5, "name": "clear", "description": "一時的なステータスをやめて元に戻す"}]},
        {"type": 1, "name": "mute", "description": "Roche をしばらく黙らせる（持ち主の DM には答えます）",
         "options": [
            {"type": 3, "name": "for", "description": "この時間だけ（30m、2h、1d）", "max_length": 10},
            {"type": 5, "name": "off", "description": "ミュートをやめる"}]},
        {"type": 1, "name": "page", "description": "状況ページ（HTML ファイル）を受け取る"},
        {"type": 1, "name": "style", "description": "このチャンネルでの話し方を足す（空で消す）",
         "options": [
            {"type": 3, "name": "text", "description": "例: ここでは丁寧に、短めに",
             "max_length": 500}]},
    ],
}


MAX_SUGGESTIONS = 25  # Discord shows at most 25


def suggest(cfg, user: dict, typed: str) -> list[dict]:
    """Settings matching what the owner has typed so far (by name or label),
    with the current value; nothing for anyone else."""
    if str(user.get("id") or "") not in cfg["owner_ids"]:
        return []
    typed = str(typed or "").strip().lower()
    out = []
    for key, label in SETTINGS:
        if typed and typed not in key.lower() and typed not in label.lower():
            continue
        name = f"{key} = {_show(_get(cfg, key))}｜{label}"
        out.append({"name": name[:100], "value": key})
    return out[:MAX_SUGGESTIONS]


class Refused(Exception):
    """Said back to the person as it is."""


def _raw() -> dict:
    return config.load_raw()


def _get(cfg, dotted: str):
    node = cfg
    for k in dotted.split("."):
        node = node[k]
    return node


def _show(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(map(str, value)) or "（なし）"
    return str(value) if value != "" else "（空）"


def handle(cfg, sub: str, opts: dict, user: dict) -> dict:
    """Do one /roche-config subcommand; returns the (private) answer."""
    uid = str(user.get("id") or "")
    if uid not in cfg["owner_ids"]:
        return embeds.make(None, "🔒 この設定は Roche の持ち主だけが変えられます。", color="bad")
    try:
        match sub:
            case "show":
                return show(cfg)
            case "set":
                done = change(uid, str(opts.get("setting")), str(opts.get("value", "")))
            case "reset":
                done = reset(uid, str(opts.get("setting")))
            case "presence":
                done = set_presence(cfg, uid, opts)
            case "mute":
                done = set_mute(uid, opts)
            case "style":
                done = set_style(uid, opts)
            case _:
                return embeds.make(None, "知らないサブコマンドです。", color="warn")
    except Refused as e:
        return embeds.make(None, f"⚠️ {e}", color="warn")
    return embeds.make(None, done, color="ok")


GROUPS = [
    ("💬 会話", ("reactions", "ack_reaction", "merge_messages", "merge_hold_seconds",
                "history_size", "typing",
                "triggers.dm", "triggers.channel", "trigger_channel_ids")),
    ("🧠 記憶・人格・リマインダー", ("memory", "memory_recap_days", "persona_refresh_days",
                                  "reminders_max_per_user")),
    ("🗣️ 自分から話しかける", ("initiative.enabled", "initiative.channel_id",
                              "initiative.quiet_hours", "initiative.max_per_day",
                              "initiative.from", "initiative.to")),
    ("🎭 ステータス", ("presence_mood", "presence_always", "presence_pool_minutes",
                      "presence_mood_minutes")),
    ("📰 ニュース", ("news.enabled", "news.channel_id", "news.topics", "news.every_minutes",
                    "news.times", "news.from", "news.to", "news.max_items")),
    ("🎂 予定・取りこぼし・スレッド", ("events.enabled", "events.followup_time",
                                    "events.birthday_time", "events.max_per_user",
                                    "missed_apology", "threads.enabled", "threads.after_messages")),
    ("📮 伝言・反応・状況ページ", ("owner_messages.enabled", "owner_messages.max_per_person_per_day",
                              "reaction_feedback", "status_push.enabled",
                              "status_push.every_minutes")),
    ("🛡️ 上限・連投・指示の混入", ("daily_wake_limit", "flood_limit.messages", "flood_limit.seconds",
                                 "injection_filter")),
    ("📋 日報・その他", ("daily_report.enabled", "daily_report.time", "summary_report.weekly",
                       "summary_report.monthly", "summary_report.weekday", "summary_report.time",
                       "doctor_daily", "timezone", "update_notify")),
]


def show(cfg) -> dict:
    from roche import guard
    from roche.store import Store

    shown, source = presence.effective(cfg)
    fields = [embeds.field(name, "\n".join(f"`{k}`: {_show(_get(cfg, k))}" for k in keys),
                           inline=False) for name, keys in GROUPS]
    until = guard.muted_until(Store().read().state)
    if until:
        fields.append(embeds.field("🔇 ミュート中", f"<t:{int(until)}:R> まで", inline=False))
    if cfg["channel_styles"]:
        fields.append(embeds.field("🎨 チャンネルごとの話し方", "\n".join(
            f"<#{cid}>: {text[:80]}" for cid, text in cfg["channel_styles"].items()), inline=False))
    if cfg["routines"]:
        fields.append(embeds.field("🗓️ 定期投稿", "\n".join(
            f"`{r['name']}` {r['time']} {','.join(r.get('days') or []) or '毎日'}"
            for r in cfg["routines"]) + "\n（変更は `roche config set routines`）", inline=False))
    fields.append(embeds.field("今のステータス", f"{presence.describe(shown)}（{source}）",
                               inline=False))
    return embeds.make("⚙️ Roche の設定", "`/roche-config set` で変更、`reset` で既定に戻せます。",
                       fields=fields)


def change(uid: str, key: str, value: str) -> str:
    if key not in SETTING_NAMES:
        raise Refused(f"{key} はここでは変えられません。")
    if len(value) > VALUE_LIMIT:
        raise Refused("値が長すぎます。")
    before = _get(config.load(), key)
    try:
        config.save(config.set_value(_raw(), key, value))
    except config.ConfigError as e:
        raise Refused(f"変えられませんでした: {e}") from None
    after = _get(config.load(), key)
    journal.record("config-set", key, by=uid, value=journal.snippet(_show(after)))
    return f"✅ `{key}` を {_show(after)} にしました（前: {_show(before)}）。"


def reset(uid: str, key: str) -> str:
    if key not in SETTING_NAMES:
        raise Refused(f"{key} はここでは変えられません。")
    raw = copy.deepcopy(_raw())
    node, keys = raw, key.split(".")
    for k in keys[:-1]:
        node = node.get(k)
        if not isinstance(node, dict):
            break
    else:
        node.pop(keys[-1], None)
    try:
        config.save(raw)
    except config.ConfigError as e:
        raise Refused(f"戻せませんでした: {e}") from None
    after = _get(config.load(), key)
    journal.record("config-set", key, by=uid, value="(default)")
    return f"✅ `{key}` を既定（{_show(after)}）に戻しました。"


def set_mute(uid: str, opts: dict) -> str:
    from roche import guard
    from roche.store import Store

    store = Store()
    if opts.get("off"):
        was = guard.muted_until(store.read().state)
        guard.set_mute(store, None, by=uid)
        return "✅ ミュートをやめました。" if was else "ミュートしていません。"
    if not opts.get("for"):
        raise Refused("for（30m、2h、1d）でミュートする時間を、やめるときは off を指定してください。")
    seconds = _seconds(str(opts["for"]))
    if seconds > 30 * 86400:
        raise Refused("ミュートは最長30日です。")
    until = guard.set_mute(store, seconds, by=uid)
    return (f"🔇 <t:{int(until)}:R> までミュートしました。持ち主の DM には答えます。"
            "リマインダーは予定どおり送ります。")


def set_style(uid: str, opts: dict) -> str:
    cid = str(opts.get("_channel_id") or "")
    if not config.SNOWFLAKE.match(cid):
        raise Refused("このチャンネルが分かりませんでした。")
    text = " ".join(str(opts.get("text") or "").split())
    try:
        config.save(config.set_value(_raw(), f"channel_styles.{cid}", text))
    except config.ConfigError as e:
        raise Refused(f"変えられませんでした: {e}") from None
    journal.record("config-set", f"channel_styles.{cid}", by=uid,
                   value=journal.snippet(text or "(removed)"))
    if not text:
        return f"✅ <#{cid}> の話し方の追加をやめました。"
    return f"✅ <#{cid}> では「{text}」を心がけます。"


def _seconds(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([mhd])", text.strip())
    if not m or int(m[1]) == 0:
        raise Refused(f"時間は 30m、2h、1d のように書いてください（{text!r}）。")
    return int(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]]


def set_presence(cfg, uid: str, opts: dict) -> str:
    if opts.get("clear"):
        cleared = presence.clear_mood()
        shown, _ = presence.effective(config.load())
        return (("✅ 一時的なステータスをやめました。" if cleared else "一時的なステータスはありません。")
                + f" 今: {presence.describe(shown)}")
    if not any(opts.get(k) is not None for k in ("text", "type", "status")):
        raise Refused("text、type、status のどれかを指定してください。")
    current = presence.normalize(cfg["presence"])
    text = opts.get("text")
    new = {"activity": text if text is not None else current["activity"],
           "type": opts.get("type") or ("custom" if text is not None else current["type"]),
           "status": opts.get("status") or current["status"]}
    errors = presence.check_entry(new, "presence")
    if errors:
        raise Refused("; ".join(errors))
    if opts.get("for"):
        seconds = _seconds(str(opts["for"]))
        presence.set_mood(new, seconds, by="user")
        until = time.time() + seconds
        result = f"✅ ステータスを {presence.describe(new)} にしました（<t:{int(until)}:R> まで）。"
    else:
        raw = _raw()
        raw["presence"] = new
        try:
            config.save(raw)
        except config.ConfigError as e:
            raise Refused(str(e)) from None
        presence.clear_mood()
        result = f"✅ いつものステータスを {presence.describe(new)} にしました。"
    journal.record("config-set", "presence", by=uid, value=journal.snippet(presence.describe(new)))
    return result
