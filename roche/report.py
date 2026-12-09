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
    from roche.store import POSTED_KINDS

    triggers = sum(1 for r in rows if r["event"] == "queued"
                   and r.get("kind") not in POSTED_KINDS)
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
    for kind, label, unit in (("routine", "🗓️ 定期投稿", "回"), ("event", "🎂 予定・誕生日の声かけ", "件"),
                              ("missed", "🙇 取りこぼしのお詫び", "回")):
        n = sum(1 for r in rows if r["event"] == "queued" and r.get("kind") == kind)
        if n:
            fields.append(embeds.field(label, f"{n}{unit}"))
    refused = {k: count.get(k, 0) for k in ("muted", "capped", "flood", "suspicious")}
    if any(refused.values()):
        fields.append(embeds.field("🛡️ 受け付けなかった発言",
                                   f"ミュート中 {refused['muted']}・上限 {refused['capped']}"
                                   f"・連投 {refused['flood']}・指示の混入 {refused['suspicious']}",
                                   inline=False))
    marked = sum(1 for r in rows if r["event"] == "queued" and r.get("suspicious"))
    if marked:
        fields.append(embeds.field("🚩 指示らしき発言（印を付けて渡した）", f"{marked}件", inline=False))
    from roche import guard

    if cfg["daily_wake_limit"]:
        n = guard.wakes_today(cfg, snap, now)
        fields.append(embeds.field("🔋 Muse を起こした回数",
                                   f"{n} / {cfg['daily_wake_limit']}回"
                                   + ("（上限に達しました）" if count.get("limit-reached") else ""),
                                   inline=False))
    until = guard.muted_until(snap, now)
    if until:
        fields.append(embeds.field("🔇 ミュート中", f"<t:{int(until)}:R> まで", inline=False))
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
    from roche import inbox

    left = inbox.listing(snap, since)
    if left:
        fields.append(embeds.field(f"📮 伝言（{len(left)}件）", "\n".join(
            f"・{m['from']['name'] or m['from']['id']}: {m['text'][:80]}" for m in left[-5:])
            + ("\n`roche inbox` で全部" if len(left) > 5 else ""), inline=False))
    promised = sum(1 for r in rows if r["event"] == "later-set")
    if promised:
        fields.append(embeds.field("⏳ あとで返す約束", f"{promised}件（今待っているもの "
                                                     f"{len(snap.get('later') or [])}件）",
                                   inline=False))
    doc = snap.get("doctor") or {}
    if doc.get("at") and doc["at"] >= since - 86400:
        probs = doc.get("problems") or []
        fields.append(embeds.field(
            "🩺 点検", ("\n".join(f"・{x[:150]}" for x in probs[:5])
                       + ("\n`roche doctor` で詳しく" if probs else ""))
            if probs else f"問題なし（{presence.local_now(cfg, doc['at']).strftime('%H:%M')}）",
            inline=False))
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


# -- weekly / monthly ----------------------------------------------------------------
WEEKDAY_JA = "月火水木金土日"
BARS = "▁▂▃▄▅▆▇█"


def summary_due(cfg, state: dict, now: float | None = None) -> str | None:
    """"week" or "month" when that summary should go out now, else None."""
    from roche.config import WEEKDAYS

    s = cfg["summary_report"]
    if not cfg["owner_ids"]:
        return None
    now = time.time() if now is None else now
    local = presence.local_now(cfg, now)
    at = local.replace(hour=int(s["time"][:2]), minute=int(s["time"][3:]), second=0,
                       microsecond=0)
    if not 0 <= now - at.timestamp() < LATE_WINDOW:
        return None
    sent = state.get("summary") or {}
    today = local.date().isoformat()
    if s["monthly"] and local.day == 1 and sent.get("month") != today:
        return "month"
    if s["weekly"] and WEEKDAYS[local.weekday()] == s["weekday"] and sent.get("week") != today:
        return "week"
    return None


def mark_summary(cfg, store, period: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with store.transaction() as tx:
        tx.state.setdefault("summary", {})[period] = presence.local_now(cfg, now).date().isoformat()


def _dates(cfg, period: str, now: float) -> tuple[list[str], list[str], str]:
    """(the period's dates, the period before, a title)."""
    import datetime as dt

    today = presence.local_now(cfg, now).date()
    if period == "week":
        cur = [today - dt.timedelta(days=i) for i in range(6, -1, -1)]
        prev = [d - dt.timedelta(days=7) for d in cur]
        title = f"📈 Roche の週報（{cur[0].strftime('%m/%d')}〜{cur[-1].strftime('%m/%d')}）"
    else:
        # The month before today (sent on the 1st); by hand mid-month: this month so far.
        end = today.replace(day=1) - dt.timedelta(days=1) if today.day == 1 else today
        start = end.replace(day=1)
        cur = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
        pend = start - dt.timedelta(days=1)
        pstart = pend.replace(day=1)
        prev = [pstart + dt.timedelta(days=i) for i in range((pend - pstart).days + 1)]
        title = f"📅 Roche の月報（{start.year}年{start.month}月）"
    return [d.isoformat() for d in cur], [d.isoformat() for d in prev], title


def _median(xs: list) -> float | None:
    return statistics.median(xs) if xs else None


def _trend(new, old) -> str:
    if not old:
        return ""
    diff = (new - old) / old * 100
    return f"（前の期間より {'+' if diff >= 0 else ''}{diff:.0f}%）"


def build_summary(cfg, period: str, now: float | None = None) -> dict:
    from roche import stats

    now = time.time() if now is None else now
    data = stats.roll(cfg, Store().read().state, now)
    cur_dates, prev_dates, title = _dates(cfg, period, now)
    cur, prev = stats.total(data["days"], cur_dates), stats.total(data["days"], prev_dates)
    fields = [
        embeds.field("💬 呼びかけ", f"{cur['triggers']}件{_trend(cur['triggers'], prev['triggers'])}",
                     inline=False),
        embeds.field("✉️ 返信", f"{cur['replied']}件"),
        embeds.field("🙈 見送り", f"{cur['skipped'] - cur['reacted']}件"),
        embeds.field("👍 リアクションだけ", f"{cur['reacted']}件"),
    ]
    own = cur["own"]
    if own:
        names = {"initiative": "話しかけ", "news": "ニュース", "routine": "定期投稿",
                 "event": "予定の声かけ", "missed": "お詫び"}
        fields.append(embeds.field("🗣️ Roche から", "・".join(
            f"{names.get(k, k)} {n}" for k, n in sorted(own.items(), key=lambda kv: -kv[1])),
            inline=False))
    m, pm = _median(cur["latency"]), _median(prev["latency"])
    if m is not None:
        change = "" if pm is None else f"（前の期間 {pm:.1f}秒）"
        fields.append(embeds.field("⏱️ 返信までの時間", f"中央値 {m:.1f}秒{change}", inline=False))
    per_day = [(d, (data["days"].get(d) or {}).get("triggers", 0)) for d in cur_dates]
    top = max((n for _, n in per_day), default=0)
    if top:
        import datetime as dt

        if period == "week":
            line = " ".join(f"{WEEKDAY_JA[dt.date.fromisoformat(d).weekday()]}{n}" for d, n in per_day)
        else:
            line = "".join(BARS[min(len(BARS) - 1, n * len(BARS) // (top + 1))] for _, n in per_day)
            busiest = max(per_day, key=lambda x: x[1])
            line += f"\n一番多かった日: {busiest[0][5:].replace('-', '/')}（{busiest[1]}件）"
        fields.append(embeds.field("📊 日ごとの呼びかけ", line, inline=False))
    people = sorted(cur["people"].items(), key=lambda kv: -kv[1])[:5]
    if people:
        fields.append(embeds.field("🙋 よく話しかけてくれた人",
                                   "\n".join(f"{i + 1}. {n}（{c}件）" for i, (n, c) in enumerate(people)),
                                   inline=False))
    chans = sorted(cur["channels"].items(), key=lambda kv: -kv[1])[:3]
    if chans:
        fields.append(embeds.field("📍 よく使われた場所",
                                   "\n".join(f"{n}（{c}件）" for n, c in chans), inline=False))
    if cur["lost"] or cur["refused"]:
        fields.append(embeds.field("⚠️ 取りこぼし・受け付けなかった発言",
                                   f"取りこぼし {cur['lost']}・受け付けなかった {cur['refused']}",
                                   inline=False))
    if cur["wakes"]:
        fields.append(embeds.field("🔋 Muse を起こした回数", f"{cur['wakes']}回", inline=False))
    if cfg["reaction_feedback"]:
        from roche import feedback

        fb = feedback.summary(len(cur_dates), now)

        def lines(rows):
            return "\n".join(f"「{r['text'][:60]}」 " + " ".join(
                f"{e}{n}" for e, n in sorted(r["reactions"].items(), key=lambda kv: -kv[1])[:4])
                for r in rows)
        if fb["liked"]:
            fields.append(embeds.field("😂 喜ばれた発言", lines(fb["liked"]), inline=False))
        if fb["disliked"]:
            fields.append(embeds.field("🤔 いまいちだった発言", lines(fb["disliked"]), inline=False))
        if fb["reactions"]:
            fields.append(embeds.field("💬 Roche の発言へのリアクション",
                                       f"{fb['reactions']}個（{fb['with_reactions']} / "
                                       f"{fb['messages']}件の発言に）", inline=False))
    return embeds.make(title, "期間中のまとめです。", fields=fields, color="roche",
                       footer=f"Roche {__version__}", timestamp=now)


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
