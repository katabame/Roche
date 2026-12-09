"""The status page: how Roche is doing, on one self-contained HTML page.

``roche status-page`` writes it to ~/.roche/status.html (``--send`` DMs it
to the owners as a file) and ``/roche-config page`` hands it privately to
an owner in Discord. No scripts, no outside files: it opens anywhere, in
light or dark mode. Everything shown is escaped; it holds names and the
first words of messages, so it is for the owners only.

``redact``: the version that leaves the VM for the web page (statuspush):
no words of anyone's messages, Roche's own included; names, places,
kinds and outcomes stay.
"""
import datetime as dt
import html
import statistics
import time

from roche import __version__, daemon, journal, presence, rest
from roche.store import POSTED_KINDS, Store

FILENAME = "roche-status.html"
LOST = ("expired", "too-old", "error", "reply-failed")
REFUSED = ("muted", "capped", "flood", "suspicious")
OUTCOME_TONE = {"replied": "ok", "skipped": "muted", "not queued": "warn", "dropped": "bad",
                "failed": "bad", "reply failed": "bad", "refused": "warn"}

CSS = """
:root{--bg:#f6f5f2;--card:#fff;--ink:#1f2328;--sub:#5f6368;--line:#e4e2dd;
--ok:#1a7f37;--warn:#9a6700;--bad:#cf222e;--accent:#6f42c1;--bar:#8b7ad6}
@media (prefers-color-scheme:dark){:root{--bg:#15161a;--card:#1f2127;--ink:#e8e6e3;
--sub:#9aa0a6;--line:#30333b;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--accent:#b392f0;
--bar:#9d8cf0}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.55 system-ui,-apple-system,"Segoe UI","Hiragino Sans","Noto Sans JP",sans-serif}
main{max-width:1080px;margin:0 auto;padding:28px 20px 48px}
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 16px;margin-bottom:20px}
h1{font-size:24px;margin:0}h2{font-size:15px;margin:0 0 12px;color:var(--sub);font-weight:600}
.meta{color:var(--sub);font-size:13px}
.grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.wide{grid-column:1/-1}
.pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:13px;font-weight:600;
border:1px solid currentColor}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}.muted{color:var(--sub)}
dl{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;margin:0}dt{color:var(--sub)}dd{margin:0}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
.stat b{display:block;font-size:24px;line-height:1.2;font-variant-numeric:tabular-nums}
.stat span{color:var(--sub);font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;color:var(--sub);font-weight:600;border-bottom:1px solid var(--line);padding:6px 8px}
td{border-bottom:1px solid var(--line);padding:6px 8px;vertical-align:top}
tr:last-child td{border-bottom:none}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.chart{width:100%;height:auto;display:block;color:var(--bar);margin-top:8px}
.scroll{overflow-x:auto;-webkit-overflow-scrolling:touch}
.scroll table{min-width:620px}
.bars{display:flex;align-items:flex-end;gap:6px;height:180px;margin-top:8px}
.col{flex:1;min-width:0;height:100%;display:flex;flex-direction:column;align-items:center;
justify-content:flex-end}
.b{width:72%;max-width:44px;background:var(--bar);border-radius:4px 4px 0 0;min-height:2px}
.v,.l{font-size:12px;color:var(--sub);font-variant-numeric:tabular-nums;white-space:nowrap}
.l{margin-top:6px}
@media (max-width:600px){.bars{gap:3px}.v,.l{font-size:10px}.col:nth-child(odd) .l{visibility:hidden}}
ul{margin:0;padding-left:18px}li{margin:3px 0}
.empty{color:var(--sub)}
footer{margin-top:24px;color:var(--sub);font-size:12px}
"""


def e(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=True)


def _ago(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = max(0, int(seconds))
    if s < 90:
        return f"{s}秒前"
    if s < 5400:
        return f"{s // 60}分前"
    if s < 172800:
        return f"{s // 3600}時間前"
    return f"{s // 86400}日前"


def _duration(seconds) -> str:
    if seconds is None:
        return "—"
    s = int(seconds)
    if s < 120:
        return f"{s}秒"
    if s < 7200:
        return f"{s // 60}分"
    return f"{s // 3600}時間{s % 3600 // 60}分"


def _pill(text: str, tone: str) -> str:
    return f'<span class="pill {tone}">{e(text)}</span>'


def _card(title: str, body: str, wide: bool = False) -> str:
    return f'<section class="card{" wide" if wide else ""}"><h2>{e(title)}</h2>{body}</section>'


def _dl(rows: list[tuple[str, str]]) -> str:
    return "<dl>" + "".join(f"<dt>{e(k)}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"


def bars(values: list[tuple[str, int]]) -> str:
    """A bar chart of [(label, value)], in plain HTML and CSS."""
    if not values:
        return '<p class="empty">まだ記録がありません</p>'
    top = max(v for _, v in values) or 1
    cols = "".join(
        f'<div class="col" title="{e(label)}: {v}件"><span class="v">{v if v else ""}</span>'
        f'<div class="b" style="height:calc((100% - 36px) * {v / top:.3f})"></div>'
        f'<span class="l">{e(label)}</span></div>' for label, v in values)
    return f'<div class="bars" role="img" aria-label="日ごとの呼びかけ">{cols}</div>'


def spark(values: list[float], height: int = 60) -> str:
    """A line of the last answer times (inline SVG)."""
    if len(values) < 2:
        return ""
    w = 600
    top = max(values) or 1
    pts = " ".join(f"{i * w / (len(values) - 1):.1f},{height - v / top * (height - 6) - 3:.1f}"
                   for i, v in enumerate(values))
    return (f'<svg class="chart" viewBox="0 0 {w} {height}" role="img" aria-label="返信までの時間">'
            f'<polyline points="{pts}" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linejoin="round"/></svg>')


def _tone(outcome: str) -> str:
    for key, tone in OUTCOME_TONE.items():
        if outcome.startswith(key):
            return tone
    return "muted"


def collect(cfg, now: float | None = None) -> dict:
    """Everything the page shows, as plain data."""
    from roche import feedback, guard, inbox, memory, stats, updater

    now = time.time() if now is None else now
    snap = Store().read()
    st = snap.state
    local = presence.local_now(cfg, now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    rows = [r for r in journal.read() if r.get("at", 0) >= midnight]
    count: dict[str, int] = {}
    for r in rows:
        count[r["event"]] = count.get(r["event"], 0) + 1
    skipped = [r for r in rows if r["event"] == "skipped"]
    reacted = sum(1 for r in skipped if "react" in (r.get("reason") or ""))
    data = {
        "cfg": cfg, "now": now, "local": local, "version": __version__, "mode": cfg.mode,
        "queue": len(snap.queue),
        "hook_ago": now - (st.get("hook") or {}).get("last_tick", 0)
        if (st.get("hook") or {}).get("last_tick") else None,
        "today": {"triggers": sum(1 for r in rows if r["event"] == "queued"
                                  and r.get("kind") not in POSTED_KINDS),
                  "replied": count.get("replied", 0), "reacted": reacted,
                  "skipped": len(skipped) - reacted,
                  "lost": sum(count.get(k, 0) for k in LOST),
                  "refused": sum(count.get(k, 0) for k in REFUSED),
                  "own": sum(1 for r in rows if r["event"] == "queued"
                             and r.get("kind") in POSTED_KINDS)},
        "wakes": guard.wakes_today(cfg, st, now), "wake_limit": cfg["daily_wake_limit"],
        "muted_until": guard.muted_until(st, now),
        "latency": [x["total"] for x in (st.get("latency") or [])[-50:] if not x.get("backfilled")],
        "traces": journal.traces(15),
        "doctor": st.get("doctor") or {},
        "reminders": len(st.get("reminders") or []),
        "later": len(st.get("later") or []),
        "inbox": inbox.listing(st, now - 7 * 86400)[-5:],
        "events": len(memory.read().get("events") or []),
        "feedback": feedback.summary(7, now) if cfg["reaction_feedback"] else None,
        "presence": presence.describe(presence.effective(cfg, now)[0]),
    }
    if cfg.mode == "gateway":
        ds = daemon.status()
        data["daemon"] = {"running": daemon.alive_pid() is not None, "state": ds.get("state"),
                          "since": ds.get("since"), "fatal": ds.get("fatal"),
                          "starts": (ds.get("starts") or [])[-6:]}
    else:
        last = st.get("last_poll")
        data["last_poll_ago"] = now - last if last else None
    try:
        p = updater.pending()
        data["update"] = p["version"] if p else None
    except Exception:  # noqa: BLE001 - the page never fails for this
        data["update"] = None
    try:
        days = stats.roll(cfg, st, now)["days"]
    except OSError:
        days = {}
    today = local.date()
    data["days"] = [((today - dt.timedelta(days=i)).strftime("%m/%d"),
                     (days.get((today - dt.timedelta(days=i)).isoformat()) or {}).get("triggers", 0))
                    for i in range(13, -1, -1)]
    return data


def build(cfg, now: float | None = None, redact: bool = False) -> str:
    d = collect(cfg, now)
    cards = []

    # -- health
    if d["mode"] == "gateway":
        dm = d["daemon"]
        if dm["running"] and dm["state"] == "ready":
            conn = _pill("接続中", "ok")
        elif dm["state"] == "fatal":
            conn = _pill("停止（要対応）", "bad")
        elif dm["running"]:
            conn = _pill(dm["state"] or "?", "warn")
        else:
            conn = _pill("停止中", "bad")
        rows = [("Discord", conn),
                ("接続から", e(_ago(d["now"] - dm["since"]) if dm.get("since") else "—"))]
        if dm.get("fatal"):
            rows.append(("理由", e(dm["fatal"])))
    else:
        ok = d["last_poll_ago"] is not None and d["last_poll_ago"] < 120
        rows = [("Discord", _pill("取得中（rest）" if ok else "取得が止まっている", "ok" if ok else "bad")),
                ("最後の取得", e(_ago(d["last_poll_ago"])))]
    hook_ok = d["hook_ago"] is not None and d["hook_ago"] < 120
    rows += [("hook", _pill(_ago(d["hook_ago"]), "ok" if hook_ok else "bad")),
             ("待っている呼びかけ", e(f"{d['queue']}件")),
             ("ステータス", e(d["presence"]))]
    if d["muted_until"]:
        rows.append(("ミュート", _pill(f"あと{_duration(d['muted_until'] - d['now'])}", "warn")))
    if d["update"]:
        rows.append(("更新", _pill(f"{d['update']} があります", "warn")))
    rows += [("リマインダー", e(f"{d['reminders']}件")), ("あとで返す約束", e(f"{d['later']}件")),
             ("覚えている予定", e(f"{d['events']}件"))]
    cards.append(_card("いまの状態", _dl(rows)))

    # -- today
    t = d["today"]
    cells = [("呼びかけ", t["triggers"]), ("返信", t["replied"]), ("リアクション", t["reacted"]),
             ("見送り", t["skipped"]), ("取りこぼし", t["lost"]), ("受け付けず", t["refused"])]
    body = '<div class="stats">' + "".join(
        f'<div class="stat"><b class="{"bad" if k == "取りこぼし" and v else ""}">{v}</b>'
        f'<span>{e(k)}</span></div>' for k, v in cells) + "</div>"
    extra = [f"Roche から {t['own']}回"]
    if d["wake_limit"]:
        extra.append(f"Muse を起こした回数 {d['wakes']} / {d['wake_limit']}")
    else:
        extra.append(f"Muse を起こした回数 {d['wakes']}")
    body += f'<p class="meta">{e("・".join(extra))}</p>'
    cards.append(_card(f"今日（{d['local'].strftime('%m/%d')}）", body))

    # -- speed
    lat = d["latency"]
    if lat:
        s = sorted(lat)
        body = _dl([("中央値", e(f"{statistics.median(s):.1f}秒")),
                    ("90%", e(f"{s[min(len(s) - 1, int(0.9 * len(s)))]:.1f}秒")),
                    ("最長", e(f"{s[-1]:.0f}秒"))]) + spark(lat)
        body += f'<p class="meta">直近{len(lat)}件の返信（受信から送信まで）</p>'
    else:
        body = '<p class="empty">まだ返信がありません</p>'
    cards.append(_card("返信までの時間", body))

    cards.append(_card("日ごとの呼びかけ（14日）", bars(d["days"]), wide=True))

    # -- recent triggers
    if d["traces"]:
        trs = []
        for tr in reversed(d["traces"]):
            at = presence.local_now(d["cfg"], tr["last_at"])
            words = "" if redact else f'<td>{e(tr.get("text", ""))}</td>'
            trs.append(f'<tr><td class="num">{e(at.strftime("%H:%M"))}</td>'
                       f'<td>{e(tr.get("kind", "?"))}</td><td>{e(tr.get("channel", ""))}</td>'
                       f'<td>{e(tr.get("author", ""))}</td>{words}'
                       f'<td class="{_tone(tr["outcome"])}">{e(tr["outcome"])}</td></tr>')
        head = "" if redact else "<th>内容</th>"
        body = ('<div class="scroll"><table><thead><tr><th>時刻</th><th>種類</th><th>場所</th><th>相手</th>'
                f"{head}<th>結果</th></tr></thead><tbody>" + "".join(trs) + "</tbody></table></div>")
    else:
        body = '<p class="empty">まだ記録がありません</p>'
    cards.append(_card("最近の呼びかけ", body, wide=True))

    # -- daemon starts
    if d["mode"] == "gateway" and d["daemon"]["starts"]:
        from roche.gateway import REASON_TEXT

        trs = []
        for s in reversed(d["daemon"]["starts"]):
            at = presence.local_now(d["cfg"], s.get("at") or 0)
            trs.append(f'<tr><td class="num">{e(at.strftime("%m/%d %H:%M"))}</td>'
                       f'<td>{e(REASON_TEXT.get(s.get("reason"), s.get("reason")))}</td>'
                       f'<td class="num">{e(_duration(s.get("offline_seconds")))}</td>'
                       f'<td>{e(s.get("launched_by") or "")}</td></tr>')
        cards.append(_card("デーモンの起動", '<div class="scroll"><table><thead><tr><th>時刻</th><th>理由</th>'
                                         "<th>止まっていた時間</th><th>起動したもの</th></tr></thead>"
                                         "<tbody>" + "".join(trs) + "</tbody></table></div>", wide=True))

    # -- doctor
    doc = d["doctor"]
    if doc.get("at"):
        probs = doc.get("problems") or []
        when = presence.local_now(d["cfg"], doc["at"]).strftime("%m/%d %H:%M")
        body = (("<ul>" + "".join(f'<li class="bad">{e(p)}</li>' for p in probs) + "</ul>")
                if probs else f'<p>{_pill("問題なし", "ok")}</p>')
        body += f'<p class="meta">最後の点検: {e(when)}</p>'
    else:
        body = '<p class="empty">まだ点検していません（`roche doctor`）</p>'
    cards.append(_card("点検", body))

    # -- inbox
    if d["inbox"]:
        body = "<ul>" + "".join(
            f"<li><b>{e(m['from']['name'] or m['from']['id'])}</b>（{e(m['where'])}）"
            + ("" if redact else f": {e(m['text'][:160])}") + "</li>"
            for m in reversed(d["inbox"])) + "</ul>"
        if redact:
            body += '<p class="meta">伝言の中身は DM と <code>roche inbox</code> で</p>'
    else:
        body = '<p class="empty">この1週間の伝言はありません</p>'
    cards.append(_card("伝言（7日）", body))

    # -- feedback
    fb = d["feedback"]
    if fb is not None:
        if fb["with_reactions"]:
            def li(r):
                reacts = " ".join(f"{k}{v}" for k, v in sorted(r["reactions"].items(),
                                                              key=lambda kv: -kv[1])[:5])
                if redact:
                    when = "今日" if not r["days_ago"] else f"{r['days_ago']}日前"
                    return f"<li>{e(when)}の発言 <span class=\"muted\">{e(reacts)}</span></li>"
                return f"<li>「{e(r['text'][:90])}」 <span class=\"muted\">{e(reacts)}</span></li>"
            body = f'<p class="meta">{fb["reactions"]}個のリアクション（{fb["with_reactions"]} / ' \
                   f'{fb["messages"]}件の発言）</p>'
            if fb["liked"]:
                body += "<p>喜ばれた発言</p><ul>" + "".join(li(r) for r in fb["liked"]) + "</ul>"
            if fb["disliked"]:
                body += "<p>いまいちだった発言</p><ul>" + "".join(li(r) for r in fb["disliked"]) + "</ul>"
        else:
            body = '<p class="empty">この1週間、Roche の発言へのリアクションはありません</p>'
        cards.append(_card("反応（7日）", body))

    stamp = d["local"].strftime("%Y-%m-%d %H:%M")
    return (
        '<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Roche の状況 {e(stamp)}</title><style>{CSS}</style></head><body><main>"
        f'<header><h1>Roche の状況</h1><span class="meta">{e(stamp)} 時点・Roche {e(d["version"])}'
        f'・{e(d["mode"])} モード</span></header>'
        f'<div class="grid">{"".join(cards)}</div>'
        + ("<footer>Roche が数分おきに送っている状況です。発言の中身は載せていません。</footer>"
           if redact else
           "<footer>このページは作成した時点の様子です。新しくするには <code>roche status-page</code> "
           "か <code>/roche-config page</code> をもう一度。名前や発言の書き出しを含むので、"
           "持ち主以外に渡さないでください。</footer>")
        + "</main></body></html>")


def send(cfg, client, page: str) -> list[str]:
    """DM the page to the owners as a file; returns who got it."""
    told = []
    for uid in cfg["owner_ids"]:
        try:
            ch = client.post("/users/@me/channels", {"recipient_id": uid})
            client.post(f"/channels/{ch['id']}/messages",
                        {"content": "📊 Roche の状況ページです。ブラウザで開いてください。",
                         "attachments": [{"id": 0, "filename": FILENAME}]},
                        files=[(FILENAME, page.encode(), "text/html")])
            told.append(uid)
        except rest.DiscordError:
            continue
    journal.record("report-status-page", "status-page", to=len(told))
    return told
