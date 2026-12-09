"""Scheduled news: at set times the hook queues a "news" item, and the
worker looks up the latest news on the owner's topics with its own tools
and posts it in its own words (or skips when there is nothing new).

Schedule: every ``every_minutes`` (counted from local midnight) inside
``from``-``to``, or at the listed ``times``. A slot is taken once; one
missed by more than GRACE (the VM was down) is skipped, not caught up.
Uses no network here: the worker does the research.

Repeats: the same story often comes out again later from another source.
Each post is split into stories (a line with a link is one story), kept
for STORY_HOURS and handed to the next rounds as ``posted_stories``; the
worker checks candidates with ``roche news-check`` and ``reply`` refuses a
post that repeats one (same link, or nearly the same words) unless it is
marked as a follow-up.
"""
import re
import time
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from roche import journal, presence
from roche.initiative import snowflake_at

GRACE = 30 * 60
POSTS_KEPT = 5     # earlier posts shown to the worker, to avoid repeats
POST_SNIPPET = 600
STORY_HOURS = 72   # how long a posted story is remembered
STORIES_KEPT = 150
STORIES_SHOWN = 60  # the newest ones, in the payload
STORY_SNIPPET = 200
SAME = 0.5          # word overlap from which two stories count as the same
SIMILAR = 0.3       # shown by news-check, for the worker to judge
URL_RE = re.compile(r"https?://[^\s<>()]+")


def _minutes(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def _slots(cfg) -> list[int]:
    """Today's slots, in minutes after local midnight."""
    n = cfg["news"]
    if n["times"]:
        return sorted({_minutes(t) for t in n["times"]})
    a, b = _minutes(n["from"]), _minutes(n["to"])
    step = n["every_minutes"]
    return [m for m in range(0, 24 * 60, step) if (a <= m < b if a < b else m >= a or m < b)]


def due_slot(cfg, state: dict, now: float) -> float | None:
    """The time of the slot to post for now, or None."""
    local = presence.local_now(cfg, now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    past = [midnight + m * 60 for m in _slots(cfg) if midnight + m * 60 <= now]
    if not past:
        return None
    slot = past[-1]
    done = (state.get("news") or {}).get("last_slot", 0)
    if slot <= done or now - slot > GRACE:
        return None
    return slot


def channel(cfg) -> str | None:
    n = cfg["news"]
    return n["channel_id"] or (cfg["trigger_channel_ids"][0]
                               if cfg["trigger_channel_ids"] else None)


def maybe_queue(cfg, store, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    n = cfg["news"]
    cid = channel(cfg)
    if not n["enabled"] or not cid:
        return None
    st = store.read().state
    slot = due_slot(cfg, st, now)
    if slot is None:
        return None
    rec = st.get("news") or {}
    info = (st.get("channels") or {}).get(cid) or {}
    item = {"message_id": snowflake_at(now), "channel_id": cid,
            "guild_id": info.get("guild_id"), "channel_name": info.get("name") or cid,
            "kind": "news", "author": {}, "from_owner": False, "content": "",
            "mentions": [], "attachments": [], "reply_to": None, "timestamp": None,
            "history": [], "topics": n["topics"], "max_items": n["max_items"],
            "since": rec.get("last_posted_at"),
            "posted_before": [p["text"] for p in rec.get("posts") or []],
            "posted_stories": [{"at": presence.local_now(cfg, x["at"]).strftime("%m-%d %H:%M"),
                                "text": x["text"], "url": x.get("url")}
                               for x in recent_stories(rec, now)[-STORIES_SHOWN:]],
            "created_at": now, "queued_at": now, "lease_until": 0}
    with store.transaction() as tx:
        news = tx.state.setdefault("news", {})
        if news.get("last_slot", 0) >= slot:
            return None  # another hook run took it
        news["last_slot"] = slot
        if any(it["channel_id"] == cid and it["kind"] == "news" for it in tx.queue):
            return None  # the last one is still being written
        tx.enqueue(item)
    journal.record("queued", item["message_id"], kind="news", channel=item["channel_name"],
                   author="(Roche)", text=journal.snippet(n["topics"] or "news"))
    return item


def remember_post(store, text: str, now: float | None = None) -> None:
    """What the worker posted, so the next round does not repeat it."""
    now = time.time() if now is None else now
    with store.transaction() as tx:
        news = tx.state.setdefault("news", {})
        posts = (news.get("posts") or []) + [{"at": now, "text": text[:POST_SNIPPET]}]
        news["posts"] = posts[-POSTS_KEPT:]
        news["last_posted_at"] = now
        fresh = [dict(x, at=now) for x in stories(text)]
        news["stories"] = (recent_stories(news, now) + fresh)[-STORIES_KEPT:]


# --- telling a story already posted ---------------------------------------

def stories(text: str) -> list[dict]:
    """The stories in a post: each line with a link (joined to the line
    before when the link stands alone), as {"text", "url"}."""
    out, prev = [], ""
    for line in text.splitlines():
        urls = URL_RE.findall(line)
        if not urls:
            if line.strip():
                prev = line
            continue
        words = _clean(URL_RE.sub(" ", line))
        if len(_norm(words)) < 15 and prev:
            words = _clean(prev + " " + words)
        out.append({"text": words[:STORY_SNIPPET], "url": normalize_url(urls[0])})
        prev = ""
    return out


def _clean(s: str) -> str:
    s = re.sub(r"[<>]", " ", s)
    s = re.sub(r"^[\s・\-*•●◆■>]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_url(url: str) -> str:
    """The same page however it is linked: no scheme, www, fragment or
    tracking parameters, no trailing slash."""
    try:
        u = urlsplit(url.strip().rstrip(".,)>」』"))
    except ValueError:
        return url.strip()
    host = (u.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    query = urlencode([(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
                       if not k.lower().startswith(("utm_", "fbclid", "gclid"))])
    return urlunsplit(("", host, u.path.rstrip("/"), query, "")).lstrip("/")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", URL_RE.sub(" ", s)).lower()
    return "".join(ch for ch in s if ch.isalnum())


def similarity(a: str, b: str) -> float:
    """Character-bigram overlap (Dice), which works for Japanese too."""
    x, y = _norm(a), _norm(b)
    ga = {x[i:i + 2] for i in range(len(x) - 1)}
    gb = {y[i:i + 2] for i in range(len(y) - 1)}
    if not ga or not gb:
        return 0.0
    return 2 * len(ga & gb) / (len(ga) + len(gb))


def recent_stories(rec: dict, now: float) -> list[dict]:
    return [x for x in rec.get("stories") or [] if now - x["at"] < STORY_HOURS * 3600]


def matches(rec: dict, text: str, url: str | None = None, now: float | None = None,
            floor: float = SIMILAR) -> list[dict]:
    """Remembered stories like this one, closest first, each with "score"
    (1.0 for the same link) and "same" (counts as a repeat)."""
    now = time.time() if now is None else now
    url = normalize_url(url) if url else None
    found = []
    for x in recent_stories(rec, now):
        score = 1.0 if url and x.get("url") == url else round(similarity(text, x["text"]), 2)
        if score >= floor:
            found.append(dict(x, score=score, same=score >= SAME))
    return sorted(found, key=lambda x: -x["score"])


def repeats(rec: dict, text: str, now: float | None = None) -> list[dict]:
    """The stories of a post about to be sent that were posted already."""
    out = []
    for s in stories(text):
        hit = matches(rec, s["text"], s["url"], now, floor=SAME)
        if hit:
            out.append({"story": s["text"], "url": s["url"], "posted": hit[0]["text"],
                        "posted_url": hit[0].get("url"), "score": hit[0]["score"]})
    return out
