#!/usr/bin/env python3
"""Daily tech digest: fetch feeds, score relevance + magnitude, write a ranked list and a digest.

Usage:  python3 digest.py [--days N] [--no-llm] [--all]
Scoring uses Claude when ANTHROPIC_API_KEY is set (and --no-llm is not given), else keyword heuristics.
Stdlib only.
"""
import argparse, concurrent.futures as cf, datetime as dt, html, json, os, re, sys
import urllib.parse, urllib.request, xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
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


def parse_feed(raw, feed):
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:  # tolerate sloppy feeds: escape bare ampersands, drop control chars
        txt = raw.decode("utf-8", "replace")
        txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", txt)
        txt = re.sub(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", txt)
        root = ET.fromstring(txt.encode("utf-8"))
    items = []
    if root.tag.endswith("feed"):  # Atom
        for e in root.findall(f"{NS_ATOM}entry"):
            link = ""
            for l in e.findall(f"{NS_ATOM}link"):
                if l.get("rel", "alternate") == "alternate":
                    link = l.get("href", "")
                    break
            summ = (e.findtext(f"{NS_ATOM}summary") or e.findtext(f"{NS_ATOM}content") or "")
            d = parse_date(e.findtext(f"{NS_ATOM}updated") or e.findtext(f"{NS_ATOM}published"))
            items.append((e.findtext(f"{NS_ATOM}title") or "", link, summ, d))
    else:  # RSS
        for e in root.iter("item"):
            d = parse_date(e.findtext("pubDate") or e.findtext("{http://purl.org/dc/elements/1.1/}date"))
            items.append((e.findtext("title") or "", e.findtext("link") or "", e.findtext("description") or "", d))
    return items


def fetch_hn(query, days):
    since = int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).timestamp())
    q = urllib.parse.urlencode({"query": query, "tags": "story", "numericFilters": f"created_at_i>{since},points>10", "hitsPerPage": 15})
    data = json.loads(http_get("https://hn.algolia.com/api/v1/search_by_date?" + q))
    out = []
    for h in data.get("hits", []):
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
        d = parse_date(h.get("created_at"))
        extra = f"HN discussion: https://news.ycombinator.com/item?id={h['objectID']} ({h.get('points')} points, {h.get('num_comments')} comments)"
        out.append((h.get("title") or "", url, extra, d))
    return out


def fetch_one(feed, days):
    try:
        raw_items = fetch_hn(feed["hn"], days) if "hn" in feed else parse_feed(http_get(feed["url"]), feed)
    except Exception as ex:
        return feed["name"], [], f"{type(ex).__name__}: {ex}"
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    items = []
    for title, link, summ, d in raw_items:
        if d is not None and d < cutoff:
            continue
        title, link = title.strip(), link.strip()
        if not title or not link:
            continue
        items.append({"source": feed["name"], "base": feed.get("base", ""), "release": feed.get("release", False),
                      "title": html.unescape(title), "url": link, "text": strip_html(summ)[:1200],
                      "date": d.isoformat() if d else ""})
    return feed["name"], items, None


# ---------- scoring ----------

def heuristic_score(it, cfg):
    blob = (it["title"] + " " + it["text"]).lower()
    topics = cfg["topics"]
    hits = sorted((w for k, w in topics.items() if k in blob), reverse=True)
    rel = (hits[0] if hits else 0) + 0.3 * sum(hits[1:3])
    rel = max(rel, topics.get(it["base"], 3) * 0.6)
    mag = 3.0
    tl = it["title"].lower()
    for k, w in cfg["magnitude_keywords"].items():
        if k in blob:
            mag += w
    if it["release"]:
        m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", it["title"])
        if m:
            minor, patch = int(m.group(2)), int(m.group(3) or 0)
            if minor == 0 and patch == 0:
                mag += 4
            elif patch == 0:
                mag += 2
            else:
                mag -= 1
        if re.search(r"rc|beta|alpha|nightly|snapshot|-dev", tl):
            mag -= 3
    it["relevance"] = round(min(10, rel), 1)
    it["magnitude"] = round(max(0, min(10, mag)), 1)
    it["summary"] = (it["text"][:220] + "…") if len(it["text"]) > 220 else it["text"]
    it["why"] = ""
    it["scored_by"] = "heuristic"


def llm_score(items, cfg):
    key = os.environ["ANTHROPIC_API_KEY"]
    for start in range(0, len(items), 40):
        batch = items[start:start + 40]
        payload = [{"id": i, "source": b["source"], "title": b["title"], "text": b["text"][:500]} for i, b in enumerate(batch)]
        prompt = (
            f"Reader profile: {cfg['profile']}\n\n"
            "Score each item for this reader. relevance (0-10): how much it matters to their stack and interests. "
            "magnitude (0-10): how big the change is (patch release=1-2, minor feature=3-5, major release/GA/deprecation/security issue=6-8, "
            "industry-shifting=9-10). Also give summary (1-2 plain sentences, what changed) and why (<=12 words, why it matters to them, or empty).\n"
            "Reply with ONLY a JSON array: [{\"id\":0,\"relevance\":0,\"magnitude\":0,\"summary\":\"\",\"why\":\"\"}, ...]\n\n"
            + json.dumps(payload))
        body = json.dumps({"model": cfg["model"], "max_tokens": 8000, "messages": [{"role": "user", "content": prompt}]}).encode()
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST", headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            resp = json.loads(r.read())
        txt = "".join(c.get("text", "") for c in resp["content"])
        arr = json.loads(txt[txt.index("["): txt.rindex("]") + 1])
        for a in arr:
            b = batch[a["id"]]
            b.update(relevance=float(a["relevance"]), magnitude=float(a["magnitude"]), summary=a.get("summary", ""),
                     why=a.get("why", ""), scored_by="claude")


# ---------- output ----------

def total(it):
    return round(0.6 * it["relevance"] + 0.4 * it["magnitude"], 1)


def write_outputs(items, day, errors, cfg):
    os.makedirs(os.path.join(ROOT, "digests"), exist_ok=True)
    base = os.path.join(ROOT, "digests", day)
    json.dump(items, open(base + ".json", "w"), indent=2, ensure_ascii=False)
    top = [i for i in items if i["score"] >= 7][:cfg["must_read_max"]]
    mid = [i for i in items if i not in top and i["score"] >= 5][:cfg["worth_max"]]
    low = [i for i in items if i not in top and i not in mid]

    def md_item(i, detail=True):
        s = f"- **[{i['title']}]({i['url']})** — {i['source']} · score **{i['score']}** (rel {i['relevance']:g}, mag {i['magnitude']:g})"
        if detail and i["summary"]:
            s += f"\n  {i['summary']}"
        if detail and i["why"]:
            s += f" _Why: {i['why']}_"
        return s

    md = [f"# Tech digest {day}", "", f"{len(items)} new items · {len(top)} must-read · scored by {items[0]['scored_by'] if items else '-'}", ""]
    for title, group, detail in (("Must read", top, True), ("Worth a look", mid, True), ("Everything else", low, False)):
        if group:
            md += [f"## {title}", ""] + [md_item(i, detail) for i in group] + [""]
    if errors:
        md += ["## Feed errors", ""] + [f"- {n}: {e}" for n, e in errors]
    open(base + ".md", "w").write("\n".join(md) + "\n")

    def card(i, detail=True):
        col = "#c0392b" if i["score"] >= 7 else "#d68910" if i["score"] >= 5 else "#7f8c8d"
        det = ""
        if detail:
            det = f"<p>{html.escape(i['summary'])}" + (f" <em>Why: {html.escape(i['why'])}</em>" if i["why"] else "") + "</p>"
        return (f"<li><span class=s style='background:{col}'>{i['score']}</span> <a href='{html.escape(i['url'])}'>{html.escape(i['title'])}</a>"
                f" <small>{html.escape(i['source'])} · rel {i['relevance']:g} · mag {i['magnitude']:g}</small>{det}</li>")

    body = "".join(f"<h2>{t}</h2><ul>{''.join(card(i, d) for i in g)}</ul>" for t, g, d in
                   (("Must read", top, True), ("Worth a look", mid, True), ("Everything else", low, False)) if g)
    err = "".join(f"<li>{html.escape(n)}: {html.escape(e)}</li>" for n, e in errors)
    page = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>Tech digest {day}</title><style>body{{font:15px/1.5 system-ui;max-width:820px;margin:2rem auto;padding:0 1rem;color:#222}}"
            "li{margin:.7rem 0;list-style:none}ul{padding:0}.s{color:#fff;border-radius:4px;padding:1px 7px;font-weight:600}small{color:#777}p{margin:.2rem 0 0 0;color:#444}</style>"
            f"<h1>Tech digest {day}</h1><p>{len(items)} new items</p>{body}" + (f"<h2>Feed errors</h2><ul>{err}</ul>" if err else ""))
    open(base + ".html", "w").write(page)
    write_index()
    return base


def write_index():
    d = os.path.join(ROOT, "digests")
    days = sorted((f[:-5] for f in os.listdir(d) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.html", f)), reverse=True)
    rows = "".join(f"<li><a href='{x}.html'>{x}</a></li>" for x in days)
    latest = f"<meta http-equiv=refresh content='0; url={days[0]}.html'>" if days else ""
    open(os.path.join(d, "index.html"), "w").write(
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>{latest}"
        f"<title>Tech digest</title><style>body{{font:16px system-ui;max-width:600px;margin:2rem auto;padding:0 1rem}}</style>"
        f"<h1>Tech digest</h1><ul>{rows}</ul>")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--all", action="store_true", help="ignore seen-state (re-include previously shown items)")
    a = ap.parse_args()
    cfg = json.load(open(os.path.join(ROOT, "config.json")))
    days = a.days or cfg["lookback_days"]

    state_path = os.path.join(ROOT, "seen.json")
    seen = {} if a.all or not os.path.exists(state_path) else json.load(open(state_path))

    items, errors = [], []
    with cf.ThreadPoolExecutor(8) as ex:
        for name, its, err in ex.map(lambda f: fetch_one(f, days), cfg["feeds"]):
            print(f"{'ERR' if err else 'ok '} {name}: {len(its)} items" + (f" ({err})" if err else ""), file=sys.stderr)
            if err:
                errors.append((name, err))
            items += its

    uniq, urls = [], set()
    for it in items:
        if it["url"] in seen or it["url"] in urls:
            continue
        urls.add(it["url"])
        uniq.append(it)
    items = uniq
    if not items:
        print("No new items.")
        return

    use_llm = bool(os.environ.get("ANTHROPIC_API_KEY")) and not a.no_llm
    for it in items:
        heuristic_score(it, cfg)
    if use_llm:
        try:
            llm_score(items, cfg)
        except Exception as ex:
            print(f"LLM scoring failed, using heuristics: {ex}", file=sys.stderr)
    for it in items:
        it["score"] = total(it)
    items.sort(key=lambda i: i["score"], reverse=True)

    day = dt.date.today().isoformat()
    base = write_outputs(items, day, errors, cfg)
    today = dt.date.today().isoformat()
    for it in items:
        seen[it["url"]] = today
    cutoff = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    json.dump({u: d for u, d in seen.items() if d >= cutoff}, open(state_path, "w"))
    print(f"Wrote {base}.md / .html / .json  ({len(items)} items, scored by {items[0]['scored_by']})")


if __name__ == "__main__":
    main()
