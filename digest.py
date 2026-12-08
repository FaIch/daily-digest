#!/usr/bin/env python3
"""Daily tech digest: fetch feeds, drop security/bug-fix noise, score relevance + magnitude, render a static site.

Usage:  python3 digest.py [--days N] [--no-llm] [--all] [--render-only]
AI scoring against interests.md: Claude if ANTHROPIC_API_KEY is set, else GitHub Models (free) if GITHUB_TOKEN
is set, else keyword heuristics. "scoring" in config.json picks: auto | anthropic | github.
Stdlib only. Output: digests/<day>.json (data), digests/<day>.html, digests/index.html (latest), digests/archive.html.
"""
import argparse, concurrent.futures as cf, datetime as dt, html, json, os, re, sys
import urllib.parse, urllib.request, xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "digests")
UA = "tech-digest/1.0 (personal feed reader)"
NS_ATOM = "{http://www.w3.org/2005/Atom}"


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except Exception:
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


# ---------- fetching ----------

def parse_feed(raw):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:  # tolerate sloppy feeds: escape bare ampersands, drop control chars
        txt = raw.decode("utf-8", "replace")
        txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt)
        txt = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", txt)
        root = ET.fromstring(txt.encode("utf-8"))
    out = []
    if root.tag.endswith("feed"):  # Atom
        for e in root.findall(f"{NS_ATOM}entry"):
            link = ""
            for l in e.findall(f"{NS_ATOM}link"):
                if l.get("rel", "alternate") == "alternate":
                    link = l.get("href", "")
                    break
            out.append({"title": e.findtext(f"{NS_ATOM}title") or "", "url": link,
                        "text": e.findtext(f"{NS_ATOM}summary") or e.findtext(f"{NS_ATOM}content") or "",
                        "d": parse_date(e.findtext(f"{NS_ATOM}updated") or e.findtext(f"{NS_ATOM}published"))})
    else:  # RSS
        for e in root.iter("item"):
            out.append({"title": e.findtext("title") or "", "url": e.findtext("link") or "",
                        "text": e.findtext("description") or "",
                        "d": parse_date(e.findtext("pubDate") or e.findtext("{http://purl.org/dc/elements/1.1/}date"))})
    return out


def fetch_hn(query, days):
    since = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp())
    q = urllib.parse.urlencode({"query": query, "tags": "story", "numericFilters": f"created_at_i>{since},points>10", "hitsPerPage": 15})
    data = json.loads(http_get("https://hn.algolia.com/api/v1/search_by_date?" + q))
    out = []
    words = [w for w in query.lower().split() if len(w) > 2]
    for h in data.get("hits", []):
        if not any(w in (h.get("title") or "").lower() for w in words):
            continue                                        # skip hits where the topic is only incidental
        hn = f"https://news.ycombinator.com/item?id={h['objectID']}"
        out.append({"title": h.get("title") or "", "url": h.get("url") or hn, "text": "",
                    "d": parse_date(h.get("created_at")), "discussion": hn,
                    "meta": f"{h.get('points')} points · {h.get('num_comments')} comments"})
    return out


def fetch_one(feed, days, cfg):
    try:
        raw = fetch_hn(feed["hn"], days) if "hn" in feed else parse_feed(http_get(feed["url"]))
    except Exception as ex:
        return feed["name"], [], f"{type(ex).__name__}: {ex}"
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    items = []
    for r in raw:
        d = r["d"]
        if d is not None and d < cutoff:
            continue
        title, url = html.unescape(r["title"].strip()), r["url"].strip()
        if not title or not url:
            continue
        it = {"source": feed["name"], "base": feed.get("base", ""), "release": feed.get("release", False),
              "keep_patches": feed.get("keep_patches", False),
              "title": title, "url": url, "text": strip_html(r["text"])[:1500], "date": d.isoformat() if d else ""}
        for k in ("discussion", "meta"):
            if r.get(k):
                it[k] = r[k]
        if feed.get("filter") and not on_topic(it, cfg):
            continue                                        # general publisher: keep only items on your topics
        items.append(it)
    items.sort(key=lambda i: i["date"], reverse=True)
    return feed["name"], items[:feed.get("max_items", 50)], None


# ---------- noise filter: no security advisories, no bug-fix-only releases ----------

SECURITY_RE = re.compile(r"\b(security|vulnerab\w*|cve-\d|exploit|advisory|patch tuesday|zero[- ]day|malware|breach)", re.I)
PRERELEASE_RE = re.compile(r"(\brc\d*\b|-rc|alpha|beta|nightly|snapshot|-dev\b|\bm\d\b)", re.I)
FEATURE_RE = re.compile(r"\b(feat\w*|new|adds?|added|introduc\w*|support\w*|enhanc\w*|improv\w*|now)\b", re.I)


def clean_text(s):
    s = re.sub(r"Download page|What's new highlights|Full Changelog:?\s*\S*", " ", s)
    s = re.sub(r"Security:?\s*Fix(?:es|ed)?\s*CVE-[\d-]+", " ", s, flags=re.I)
    s = re.sub(r"CVE-\d{4}-\d+", " ", s)
    s = re.sub(r"#\d+\s*,?\s*(@[\w\-\[\]]+)?", " ", s)      # PR refs and authors from release notes
    s = re.sub(r"@[\w\-]+\[bot\]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def is_noise(it):
    if SECURITY_RE.search(it["title"]):
        return True
    if not it.get("release"):
        return False
    t = it["title"]
    if PRERELEASE_RE.search(t):
        return True
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", t)
    if m and int(m.group(3)) > 0 and int(m.group(3)) % 10 != 0 and not it.get("keep_patches"):
        return True                                       # patch release (Kotlin x.y.20-style tooling releases are kept)
    body = clean_text(it["text"])
    return not FEATURE_RE.search(body)                     # release notes with only fixes


# ---------- scoring ----------

def has(key, text):
    return re.search(r"(?<![a-z0-9])" + re.escape(key), text) is not None


def on_topic(it, cfg, min_w=5):
    blob = (it["title"] + " " + it["text"]).lower()
    return any(w >= min_w and has(k, blob) for k, w in cfg["topics"].items())


AI_TITLE_RE = re.compile(r"\b(ai|a\.i\.|llms?|ki|agents?|agentic|gpt|chatgpt|copilot|genai|inference|openai|anthropic|claude|gemini)\b", re.I)


def category_of(it, cfg):
    if AI_TITLE_RE.search(it["title"]):
        return "AI & Claude"                                # AI-themed stories count toward the AI cap wherever they come from
    blob = (it["title"] + " " + it["text"]).lower()
    best, best_w = None, -1
    for key, w in cfg["topics"].items():
        if has(key, it["title"].lower()):
            w += 20                                         # title matches win
        elif not has(key, blob):
            continue
        if w > best_w and key in cfg["topic_category"]:
            best, best_w = key, w
    return cfg["topic_category"].get(best or it["base"], "Other")


def heuristic_score(it, cfg):
    blob = (it["title"] + " " + it["text"]).lower()
    topics = cfg["topics"]
    hits = sorted((w for k, w in topics.items() if has(k, blob)), reverse=True)
    rel = (hits[0] if hits else 0) + 0.3 * sum(hits[1:3])
    rel = max(rel, topics.get(it["base"], 3) * 0.6)
    mag = 3.0
    for k, w in cfg["magnitude_keywords"].items():
        if has(k, blob):
            mag += w
    if it["release"]:
        m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", it["title"])
        if m:
            minor, patch = int(m.group(2)), int(m.group(3) or 0)
            mag += 4 if (minor == 0 and patch == 0) else 2 if patch == 0 else 0
    text = clean_text(it["text"])
    it["relevance"] = round(min(10, rel), 1)
    it["magnitude"] = round(max(0, min(10, mag)), 1)
    it["summary"] = (text[:260].rsplit(" ", 1)[0] + "…") if len(text) > 260 else text
    it["why"] = ""
    it["scored_by"] = "heuristic"


def load_interests(cfg):
    path = os.path.join(ROOT, "interests.md")
    return open(path).read().strip() if os.path.exists(path) else cfg.get("profile", "")


def pick_provider(cfg):
    """anthropic if ANTHROPIC_API_KEY is set, else GitHub Models if GITHUB_TOKEN is set (free in Actions), else None."""
    want = cfg.get("scoring", "auto")
    if want in ("auto", "anthropic") and os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if want in ("auto", "github") and os.environ.get("GITHUB_TOKEN"):
        return "github"
    return None


def ask_model(provider, prompt, cfg):
    if provider == "anthropic":
        body = {"model": cfg["model"], "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]}
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(), method="POST", headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01", "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            return "".join(c.get("text", "") for c in json.loads(r.read())["content"])
    body = {"model": cfg["github_model"], "max_tokens": 3000, "temperature": 0.2, "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request("https://models.github.ai/inference/chat/completions", data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]


def llm_score(items, cfg, provider):
    interests = load_interests(cfg)
    label = "claude" if provider == "anthropic" else "github-models"
    size = cfg.get("batch_size", 15)                       # small batches stay under GitHub Models' per-request token limit
    for start in range(0, len(items), size):
        batch = items[start:start + size]
        payload = [{"id": i, "source": b["source"], "title": b["title"], "text": clean_text(b["text"])[:400]} for i, b in enumerate(batch)]
        prompt = (
            "You score articles for a personal tech news digest. The reader describes their interests here:\n"
            f"<interests>\n{interests}\n</interests>\n\n"
            "The digest is about NEW things and CHANGES: launches, new features, releases with new capabilities, deprecations, "
            "ecosystem news and notable articles. Mark skip=true for anything the reader says they do not want, and always for "
            "security advisories, CVE/vulnerability notices, bug-fix-only releases and marketing/event posts.\n"
            "For every item give: relevance (0-10, how much it matters to this reader); "
            "magnitude (0-10, how big the change is: small feature=2-4, notable feature/minor release=4-6, "
            "major release/GA/deprecation/new model=7-8, industry-shifting=9-10); "
            "summary (1-2 plain English sentences on what is new, even if the article is Norwegian; never mention bug fixes or CVEs); "
            "why (<=12 words on why it matters to this reader, or empty).\n"
            "Reply with ONLY a JSON array, no prose: "
            '[{"id":0,"skip":false,"relevance":0,"magnitude":0,"summary":"","why":""}]\n\n'
            + json.dumps(payload, ensure_ascii=False))
        txt = ask_model(provider, prompt, cfg)
        for a in json.loads(txt[txt.index("["): txt.rindex("]") + 1]):
            if not isinstance(a.get("id"), int) or not 0 <= a["id"] < len(batch):
                continue
            b = batch[a["id"]]
            b.update(skip=bool(a.get("skip")), relevance=float(a.get("relevance", 0)), magnitude=float(a.get("magnitude", 0)),
                     summary=a.get("summary", ""), why=a.get("why", ""), scored_by=label)


def total(it):
    return round(0.6 * it["relevance"] + 0.4 * it["magnitude"], 1)


# ---------- rendering ----------

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#16181d;--mute:#667085;--line:#e6e8ec;--soft:#eef0f3;--accent:#4f46e5}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--ink:#e8eaee;--mute:#9098a8;--line:#262a33;--soft:#20242c;--accent:#8b85ff}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif;-webkit-font-smoothing:antialiased}
a{color:inherit;text-decoration:none}
.wrap{max-width:880px;margin:0 auto;padding:28px 20px 64px}
header{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-bottom:22px}
.brand{font-size:13px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--accent)}
h1{font-size:30px;line-height:1.15;margin:4px 0 6px;letter-spacing:-.02em}
.sub{color:var(--mute);font-size:14px}
nav.days{display:flex;gap:6px}
nav.days a,nav.days span{font-size:13px;padding:6px 11px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--mute)}
nav.days a:hover{color:var(--ink);border-color:var(--mute)}
nav.days span{opacity:.4}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 26px}
.chip{border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:999px;padding:6px 13px;font:inherit;font-size:13px;cursor:pointer;display:flex;align-items:center;gap:7px}
.chip .dot{width:8px;height:8px;border-radius:50%}
.chip .n{color:var(--mute);font-size:12px}
.chip.on{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.chip.on .n{color:inherit;opacity:.7}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:var(--mute);margin:34px 0 12px;font-weight:600}
.top{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:18px 18px 16px;display:flex;flex-direction:column;gap:8px;transition:border-color .15s,transform .15s}
.card:hover{border-color:var(--mute);transform:translateY(-1px)}
.card.lead{grid-column:1/-1;padding:22px 24px}
.card.lead .t{font-size:21px}
.meta{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mute);flex-wrap:wrap}
.tag{font-size:11px;font-weight:600;padding:2px 8px;border-radius:999px;letter-spacing:.02em}
.t{font-size:16.5px;font-weight:650;line-height:1.3;letter-spacing:-.01em}
.t:hover{color:var(--accent)}
.s{color:var(--mute);margin:0;font-size:14px;display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical;overflow:hidden}
.row .s{-webkit-line-clamp:2}
.why{font-size:13px;color:var(--ink);background:var(--soft);border-radius:8px;padding:6px 10px;margin:2px 0 0}
.foot{display:flex;align-items:center;justify-content:space-between;margin-top:auto;padding-top:6px;gap:10px}
.score{display:flex;align-items:center;gap:10px;font-size:12px;color:var(--mute)}
.num{font-weight:700;font-size:13px;color:var(--ink);min-width:28px}
.bar{display:flex;align-items:center;gap:5px}
.bar i{display:block;width:44px;height:5px;border-radius:3px;background:var(--soft);overflow:hidden}
.bar i b{display:block;height:100%;background:var(--accent)}
.links{font-size:12px;color:var(--mute)}
.links a:hover{color:var(--ink)}
.list{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.row{display:grid;grid-template-columns:38px 1fr;gap:12px;padding:13px 16px;border-top:1px solid var(--line);align-items:start}
.row:first-child{border-top:0}
.row .num{padding-top:2px}
.row .t{font-size:15px;font-weight:600}
.row .s{font-size:13.5px;margin-top:3px}
.row .meta{margin-top:5px}
.hide{display:none!important}
.empty{color:var(--mute);text-align:center;padding:40px 0}
footer{margin-top:44px;color:var(--mute);font-size:12px;text-align:center}
footer a{text-decoration:underline}
.arch a.day{display:block;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px;margin-bottom:10px}
.arch a.day:hover{border-color:var(--mute)}
.arch .d{font-weight:650}
.arch ul{margin:6px 0 0;padding-left:18px;color:var(--mute);font-size:13.5px}
"""

JS = """
const chips=[...document.querySelectorAll('.chip')];
chips.forEach(c=>c.onclick=()=>{chips.forEach(x=>x.classList.toggle('on',x===c));const cat=c.dataset.cat;
document.querySelectorAll('[data-cat]').forEach(el=>{if(!el.classList.contains('chip'))el.classList.toggle('hide',cat!=='all'&&el.dataset.cat!==cat)});
document.querySelectorAll('section').forEach(s=>s.classList.toggle('hide',!s.querySelector('[data-cat]:not(.hide)')));});
"""


def esc(s):
    return html.escape(str(s or ""), quote=True)


def fmt_day(day, long=True):
    d = dt.date.fromisoformat(day)
    return d.strftime("%A %-d %B %Y") if long else d.strftime("%a %-d %b")


def fmt_when(iso):
    if not iso:
        return ""
    try:
        return dt.datetime.fromisoformat(iso).strftime("%-d %b")
    except ValueError:
        return ""


def page(title, body, script=""):
    return (f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=color-scheme content='light dark'><title>{esc(title)}</title><style>{CSS}</style>"
            f"<body><div class=wrap>{body}</div>" + (f"<script>{script}</script>" if script else "") + "</body></html>")


def render_day(day, items, cfg, prev_day, next_day, is_index=False):
    colors = cfg["category_colors"]

    def tag(it):
        c = colors.get(it["category"], "#64748b")
        return f"<span class=tag style='color:{c};background:{c}1f'>{esc(it['category'])}</span>"

    def bars(it):
        return (f"<span class=num>{it['score']:.1f}</span>"
                f"<span class=bar title='Relevance {it['relevance']:g}/10'>rel <i><b style='width:{it['relevance']*10:.0f}%'></b></i></span>"
                f"<span class=bar title='Magnitude {it['magnitude']:g}/10'>mag <i><b style='width:{it['magnitude']*10:.0f}%'></b></i></span>")

    def links(it):
        return f"<a href='{esc(it['discussion'])}' target=_blank rel=noopener>discussion ↗</a>" if it.get("discussion") else ""

    def card(it, lead=False):
        why = f"<p class=why>{esc(it['why'])}</p>" if it.get("why") else ""
        summ = f"<p class=s>{esc(it['summary'])}</p>" if it.get("summary") else ""
        return (f"<article class='card{' lead' if lead else ''}' data-cat='{esc(it['category'])}'>"
                f"<div class=meta>{tag(it)}<span>{esc(it['source'])}</span><span>{fmt_when(it['date'])}</span></div>"
                f"<a class=t href='{esc(it['url'])}' target=_blank rel=noopener>{esc(it['title'])}</a>{summ}{why}"
                f"<div class=foot><div class=score>{bars(it)}</div><div class=links>{links(it)}</div></div></article>")

    def row(it, detail=True):
        summ = f"<p class=s>{esc(it['summary'])}</p>" if detail and it.get("summary") else ""
        extra = f"<span>{esc(it.get('meta', ''))}</span>" if it.get("meta") else ""
        return (f"<div class=row data-cat='{esc(it['category'])}'><span class=num>{it['score']:.1f}</span><div>"
                f"<a class=t href='{esc(it['url'])}' target=_blank rel=noopener>{esc(it['title'])}</a>{summ}"
                f"<div class=meta>{tag(it)}<span>{esc(it['source'])}</span><span>{fmt_when(it['date'])}</span>{extra}"
                f"{('<span>' + links(it) + '</span>') if links(it) else ''}</div></div></div>")

    top = [i for i in items if i["score"] >= cfg["top_min_score"]][:cfg["top_max"]]
    notable = [i for i in items if i not in top]

    counts = {}
    for i in items:
        counts[i["category"]] = counts.get(i["category"], 0) + 1
    chips = [f"<button class='chip on' data-cat=all>All <span class=n>{len(items)}</span></button>"]
    for cat in cfg["category_order"] + sorted(c for c in counts if c not in cfg["category_order"]):
        if counts.get(cat):
            chips.append(f"<button class=chip data-cat='{esc(cat)}'><span class=dot style='background:{colors.get(cat, '#64748b')}'></span>"
                         f"{esc(cat)} <span class=n>{counts[cat]}</span></button>")

    nav = ((f"<a href='{prev_day}.html'>← {fmt_day(prev_day, False)}</a>" if prev_day else "<span>←</span>")
           + (f"<a href='{next_day}.html'>{fmt_day(next_day, False)} →</a>" if next_day else "<span>→</span>")
           + "<a href='archive.html'>Archive</a>")
    body = (f"<header><div><div class=brand>Tech digest</div><h1>{fmt_day(day)}</h1>"
            f"<div class=sub>{len(items)} picks · Kotlin, Kafka, AI and cloud</div></div><nav class=days>{nav}</nav></header>"
            f"<div class=chips>{''.join(chips)}</div>")
    if not items:
        body += "<p class=empty>Nothing new today.</p>"
    if top:
        body += "<section><h2>Top stories</h2><div class=top>" + "".join(card(it, lead=(n == 0)) for n, it in enumerate(top)) + "</div></section>"
    if notable:
        body += "<section><h2>Also worth reading</h2><div class=list>" + "".join(row(it) for it in notable) + "</div></section>"
    scored = items[0]["scored_by"] if items else "-"
    body += f"<footer>Scored by {esc(scored)} · score = 0.6 × relevance + 0.4 × magnitude · <a href='archive.html'>All days</a></footer>"
    return page(f"Tech digest · {fmt_day(day, False)}", body, JS)


def render_archive(days_data, cfg):
    rows = []
    for day, items in days_data:
        heads = "".join(f"<li>{esc(i['title'])}</li>" for i in items[:3])
        rows.append(f"<a class=day href='{day}.html'><div class=d>{fmt_day(day)}</div>"
                    f"<div class=sub>{len(items)} updates</div><ul>{heads}</ul></a>")
    body = (f"<header><div><div class=brand>Tech digest</div><h1>Archive</h1></div>"
            f"<nav class=days><a href='index.html'>Latest</a></nav></header><div class=arch>{''.join(rows)}</div>")
    return page("Tech digest · Archive", body)


def prepare(items, cfg):
    """Apply filter + category + score to stored items (also used to re-render old days with current rules)."""
    out = []
    for it in items:
        if it.get("skip") or is_noise(it):
            continue
        if it.get("scored_by", "heuristic") == "heuristic":
            heuristic_score(it, cfg)
        it["title"] = re.sub(r"^\[(Launched|In preview|In development|Retirement)\]\s*", "", it["title"])
        it["category"] = category_of(it, cfg)
        it["score"] = total(it)
        if it["score"] >= cfg["min_score"]:
            out.append(it)
    out.sort(key=lambda i: i["score"], reverse=True)
    picked, per_cat = [], {}
    caps = cfg.get("category_max", {})
    for it in out:                                          # keep the mix balanced: cap categories like AI
        n = per_cat.get(it["category"], 0)
        if n >= caps.get(it["category"], cfg["daily_max"]):
            continue
        per_cat[it["category"]] = n + 1
        picked.append(it)
    return picked[:cfg["daily_max"]]


def render_site(cfg):
    days = sorted((f[:-5] for f in os.listdir(OUT) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", f)))
    data = [(d, prepare(json.load(open(os.path.join(OUT, d + ".json"))), cfg)) for d in days]
    for n, (day, items) in enumerate(data):
        prev_day = days[n - 1] if n > 0 else None
        next_day = days[n + 1] if n + 1 < len(days) else None
        html_s = render_day(day, items, cfg, prev_day, next_day)
        open(os.path.join(OUT, day + ".html"), "w").write(html_s)
        if n == len(days) - 1:
            open(os.path.join(OUT, "index.html"), "w").write(html_s)
    open(os.path.join(OUT, "archive.html"), "w").write(render_archive(list(reversed(data)), cfg))
    for f in os.listdir(OUT):                               # old markdown output is no longer produced
        if f.endswith(".md"):
            os.remove(os.path.join(OUT, f))


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--all", action="store_true", help="ignore seen-state (re-include previously shown items)")
    ap.add_argument("--render-only", action="store_true", help="re-render pages from stored JSON, no fetching")
    a = ap.parse_args()
    cfg = json.load(open(os.path.join(ROOT, "config.json")))
    os.makedirs(OUT, exist_ok=True)
    if a.render_only:
        render_site(cfg)
        print("Re-rendered site.")
        return
    days = a.days or cfg["lookback_days"]

    state_path = os.path.join(ROOT, "seen.json")
    seen = {} if a.all or not os.path.exists(state_path) else json.load(open(state_path))

    items = []
    with cf.ThreadPoolExecutor(8) as ex:
        for name, its, err in ex.map(lambda f: fetch_one(f, days, cfg), cfg["feeds"]):
            print(f"{'ERR' if err else 'ok '} {name}: {len(its)} items" + (f" ({err})" if err else ""), file=sys.stderr)
            items += its

    uniq, urls = [], set()
    for it in items:
        if it["url"] in seen or it["url"] in urls or is_noise(it):
            continue
        urls.add(it["url"])
        uniq.append(it)
    items = uniq

    if items:
        for it in items:
            heuristic_score(it, cfg)
        provider = None if a.no_llm else pick_provider(cfg)
        if provider:
            try:
                llm_score(items, cfg, provider)
            except Exception as ex:
                print(f"AI scoring ({provider}) failed, using heuristics: {ex}", file=sys.stderr)

    day = dt.date.today().isoformat()
    path = os.path.join(OUT, day + ".json")
    existing = json.load(open(path)) if os.path.exists(path) else []
    have = {i["url"] for i in existing}
    merged = existing + [i for i in items if i["url"] not in have]
    if merged:
        json.dump(merged, open(path, "w"), indent=2, ensure_ascii=False)
    render_site(cfg)

    for it in items:
        seen[it["url"]] = day
    cutoff = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    json.dump({u: d for u, d in seen.items() if d >= cutoff}, open(state_path, "w"))
    kept = sum(1 for i in items if not i.get("skip"))
    print(f"{len(items)} new items ({kept} kept) for {day}, scored by {items[0]['scored_by'] if items else '-'}")


if __name__ == "__main__":
    main()
