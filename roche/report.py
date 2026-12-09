"""The daily report: a DM to the owners with how the day went.

The hook decides when (daily_report.time, local; sent at most three
hours late, once a day) and runs ``roche report --send`` in the
background, so it never waits on Discord.
"""

import statistics
import time

from roche import __version__, daemon, embeds, journal, presence, rest
from roche.store import Store

LATE_WINDOW = 3 * 3600


def due(cfg, state: dict, now: float | None = None) -> bool:
    rep = cfg["daily_report"]
    if not rep["enabled"] or not cfg["owner_ids"]:
        return False
    now = time.time() if now is None else now
    local = presence.local_now(cfg, now)
    at = local.replace(hour=int(rep["time"][:2]), minute=int(rep["time"][3:]),
                       second=0, microsecond=0)
    if not 0 <= now - at.timestamp() < LATE_WINDOW:
        return False
    return (state.get("report") or {}).get("date") != local.date().isoformat()


def mark_sent(cfg, store, now: float | None = None) -> float:
    """Record today's report; returns when the last one was (the period)."""
    now = time.time() if now is None else now
    with store.transaction() as tx:
        rec = tx.state.get("report") or {}
        since = max(rec.get("at") or now - 86400, now - 7 * 86400)
        tx.state["report"] = {"date": presence.local_now(cfg, now).date().isoformat(),
                              "at": now, "since": since}
    return since


def build_embed(cfg, since: float, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    rows = [r for r in journal.read() if r.get("at", 0) >= since]
    count = {}
    for r in rows:
        count[r["event"]] = count.get(r["event"], 0) + 1
    skipped = [r for r in rows if r["event"] == "skipped"]
    reacted = sum(1 for r in skipped if "react" in (r.get("reason") or ""))
    lost = {k: count.get(k, 0) for k in ("expired", "too-old", "error", "reply-failed")}
    snap = Store().read().state
    totals = [x["total"] for x in snap.get("latency") or []
              if x.get("at", 0) >= since and not x.get("backfilled")]
    starts = [s for s in daemon.status().get("starts") or []
              if isinstance(s, dict) and s.get("at", 0) >= since]
    reasons = {}
    for s in starts:
        reasons[s.get("reason")] = reasons.get(s.get("reason"), 0) + 1
    local = presence.local_now(cfg, now)
    triggers = sum(1 for r in rows if r["event"] == "queued"
                   and r.get("kind") not in ("initiative", "news"))
    fields = [
        embeds.field("💬 呼びかけ", f"{triggers}件"),
        embeds.field("✉️ 返信", f"{count.get('replied', 0)}件"),
        embeds.field("👍 リアクションだけ", f"{reacted}件"),
        embeds.field("🙈 見送り", f"{len(skipped) - reacted}件"),
    ]
    if count.get("merged"):
        fields.append(embeds.field("🧩 まとめて返信", f"{count['merged']}件"))
    ini = sum(1 for r in rows if r["event"] == "queued" and r.get("kind") == "initiative")
    if ini:
        fields.append(embeds.field("🗣️ 自分から話しかけた", f"{ini}回"))
    news_rounds = sum(1 for r in rows if r["event"] == "queued" and r.get("kind") == "news")
    if news_rounds:
        fields.append(embeds.field("📰 ニュース", f"{news_rounds}回"))
    if totals:
        fields.append(embeds.field("⏱️ 返信までの時間",
                                   f"中央値 {statistics.median(totals):.1f}秒（最長 {max(totals):.0f}秒）",
                                   inline=False))
    if any(lost.values()):
        fields.append(embeds.field("⚠️ 取りこぼし",
                                   f"期限切れ {lost['expired']}・古すぎ {lost['too-old']}"
                                   f"・受け取り失敗 {lost['error']}・送信失敗 {lost['reply-failed']}"
                                   "\n詳しくは `roche trace`", inline=False))
    else:
        fields.append(embeds.field("✅ 取りこぼし", "なし", inline=False))
    if starts:
        fields.append(embeds.field("🖥️ デーモンの起動",
                                   f"{len(starts)}回（VM 再起動・切り替え {reasons.get('vm-reboot', 0)}"
                                   f"・異常終了 {reasons.get('crash', 0)}"
                                   f"・その他 {reasons.get('start', 0)}）", inline=False))
    else:
        fields.append(embeds.field("🖥️ デーモン", "止まらず稼働", inline=False))
    if count.get("reminder-fired") or count.get("reminder-set"):
        fields.append(embeds.field("⏰ リマインダー",
                                   f"登録 {count.get('reminder-set', 0)}"
                                   f"・送信 {count.get('reminder-fired', 0)}"
                                   f"（残り {len(snap.get('reminders') or [])}）", inline=False))
    if count.get("persona-updated"):
        last = [r for r in rows if r["event"] == "persona-updated"][-1]
        fields.append(embeds.field("🎭 ペルソナ", f"書き直しました（+{last.get('added', 0)}"
                                                 f" / -{last.get('removed', 0)} 行）。"
                                                 "`roche persona history` で前の版", inline=False))
    from roche import updater

    p = updater.pending()
    if p:
        fields.append(embeds.field("🆕 更新", f"{__version__} → {p['version']} があります"
                                              "（DM で「更新して」）", inline=False))
    hours = round((now - since) / 3600)
    return embeds.make(f"📋 Roche の日報（{local.strftime('%m/%d')}）",
                       f"直近 {hours} 時間のまとめです。", fields=fields,
                       color="warn" if any(lost.values()) else "roche",
                       footer=f"Roche {__version__}" + ("" if p else "（最新）"),
                       timestamp=now)


def build(cfg, since: float, now: float | None = None) -> str:
    """The report as plain text (for the terminal)."""
    return embeds.to_text(build_embed(cfg, since, now))


def send(cfg, client, report: dict) -> list[str]:
    told = []
    for uid in cfg["owner_ids"]:
        try:
            ch = client.post("/users/@me/channels", {"recipient_id": uid})
            embeds.send(client, ch["id"], report)
            told.append(uid)
        except rest.DiscordError:
            continue
    journal.record("report-sent", "report", to=len(told))
    return told
