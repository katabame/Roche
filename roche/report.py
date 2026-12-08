"""The daily report: a DM to the owners with how the day went.

The hook decides when (daily_report.time, local; sent at most three
hours late, once a day) and runs ``roche report --send`` in the
background, so it never waits on Discord.
"""
from __future__ import annotations

import statistics
import time

from roche import __version__, daemon, journal, presence, rest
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


def build(cfg, since: float, now: float | None = None) -> str:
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
    date = presence.local_now(cfg, now).strftime("%m/%d")
    triggers = sum(1 for r in rows if r["event"] == "queued" and r.get("kind") != "initiative")
    lines = [f"📋 Roche の日報（{date}）",
             f"・呼びかけ: {triggers}件（返信 {count.get('replied', 0)}"
             f"・リアクションだけ {reacted}・見送り {len(skipped) - reacted}"
             f"・まとめて返信 {count.get('merged', 0)}）"]
    if any(lost.values()):
        lines.append(f"・取りこぼし: 期限切れ {lost['expired']}・古すぎ {lost['too-old']}"
                     f"・受け取り失敗 {lost['error']}・送信失敗 {lost['reply-failed']}")
    else:
        lines.append("・取りこぼし: なし")
    if totals:
        lines.append(f"・返信までの時間: 中央値 {statistics.median(totals):.1f}秒"
                     f"（最長 {max(totals):.0f}秒）")
    if starts:
        lines.append(f"・デーモンの起動: {len(starts)}回（VM 再起動 {reasons.get('vm-reboot', 0)}"
                     f"・異常終了 {reasons.get('crash', 0)}・その他 {reasons.get('start', 0)}）")
    else:
        lines.append("・デーモン: 止まらず稼働")
    if count.get("reminder-fired") or count.get("reminder-set"):
        lines.append(f"・リマインダー: 登録 {count.get('reminder-set', 0)}"
                     f"・送信 {count.get('reminder-fired', 0)}"
                     f"（残り {len(snap.get('reminders') or [])}）")
    ini = sum(1 for r in rows if r["event"] == "queued" and r.get("kind") == "initiative")
    if ini:
        lines.append(f"・自分から話しかけた: {ini}回")
    from roche import updater

    p = updater.pending()
    lines.append(f"・更新: {__version__} → {p['version']} があります（DM で「更新して」）"
                 if p else f"・バージョン: {__version__}（最新）")
    return "\n".join(lines)


def send(cfg, client, text: str) -> list[str]:
    told = []
    for uid in cfg["owner_ids"]:
        try:
            ch = client.post("/users/@me/channels", {"recipient_id": uid})
            client.post(f"/channels/{ch['id']}/messages",
                        {"content": text, "allowed_mentions": {"parse": []}})
            told.append(uid)
        except rest.DiscordError:
            continue
    journal.record("report-sent", "report", to=len(told))
    return told
