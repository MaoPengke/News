#!/usr/bin/env python3
"""Reads sources.csv, fetches each feed, writes docs/index.html.

Standard library only. Run:  python3 build.py
"""
import csv
import html
import shutil
import re
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

HERE = Path(__file__).parent
CSV_PATH = HERE / "sources.csv"
OUT_PATH = HERE / "docs" / "index.html"

FILTERS_PATH = HERE / "filters.txt"
FOLDER_ORDER = ["news", "analysis", "covid", "sports", "local", "culture", "tech"]

MAX_AGE_DAYS = 7          # drop anything older than this
MAX_PER_SOURCE = 40       # newest N from each source
TIMEOUT = 20
USER_AGENT = "Mozilla/5.0 (compatible; PersonalNewsPage/1.0)"


# ---------- reading the sheet ----------

def read_sources(path):
    sources = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            if not row.get("Name"):
                continue
            sources.append({
                "name": row["Name"],
                "site": row.get("Website", ""),
                "feed": row.get("Feed address", ""),
                "type": row.get("Type", "").lower(),
                "folder": row.get("Folder", "").lower() or "other",
            })
    return sources


def feed_url(src):
    """Work out the real address to fetch, or None if this type has no feed."""
    t, feed = src["type"], src["feed"]
    if t == "rss":
        return feed or None
    if t == "bluesky":
        handle = feed.lstrip("@")
        return f"https://bsky.app/profile/{handle}/rss" if handle else None
    if t == "mastodon":
        if not feed:
            return None
        return feed if feed.endswith(".rss") else feed.rstrip("/") + ".rss"
    return None  # page / email: not built yet


# ---------- fetching and parsing ----------

def fetch(url):
    req = Request(url, headers={"User-Agent": USER_AGENT,
                                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
    with urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def local(tag):
    """Tag name without its namespace."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def child_text(el, *names):
    for c in el:
        if local(c.tag) in names:
            text = "".join(c.itertext()).strip()
            if text:
                return text
    return ""


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc)


def parse_feed(data):
    """Handles RSS 2.0, Atom and RSS 1.0 (RDF). Returns a list of entry dicts."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        # some feeds have a bare & that breaks strict XML; escape those and retry once
        fixed = re.sub(rb"&(?!(?:[A-Za-z]+|#[0-9]+|#x[0-9A-Fa-f]+);)", b"&amp;", data)
        root = ET.fromstring(fixed)
    entries = []
    for el in root.iter():
        kind = local(el.tag)
        if kind not in ("item", "entry"):
            continue
        title = clean(child_text(el, "title"))
        if not title:  # e.g. Bluesky/Mastodon posts: use the start of the post text
            body = clean(child_text(el, "description", "summary", "content", "encoded"))
            title = body[:200] + ("…" if len(body) > 200 else "")
        link = ""
        for c in el:
            if local(c.tag) == "link":
                link = c.get("href") or (c.text or "").strip()
                if link:
                    break
        date = parse_date(child_text(el, "pubDate", "published", "updated", "date"))
        cats = [clean(c.text) for c in el if local(c.tag) == "category" and c.text]
        if title and link.startswith(("http://", "https://")):
            entries.append({"title": title, "link": link, "date": date, "cats": cats})
    return entries


def describe(data):
    """Short description of what a site sent back, for the problems list."""
    head = re.sub(r"\s+", " ", data[:160].decode("utf-8", "replace")).strip()
    n = data.count(b"<item") + data.count(b"<entry")
    return f"Received {len(data)} bytes, {n} item/entry tags. Starts: {head}"


def load_source(src):
    """Returns (entries, problem_message_or_None)."""
    url = feed_url(src)
    if url is None:
        return [], "page reader not built yet" if src["type"] == "page" else "no feed address"
    try:
        data = fetch(url)
        entries = parse_feed(data)
    except Exception as e:  # network, HTTP, bad XML: report it, keep going
        return [], f"{type(e).__name__}: {e}"
    if not entries:
        return [], "feed loaded but had no entries. " + describe(data)
    return entries, None


# ---------- filters ----------
# One rule per line in filters.txt. Anything after # is a comment.
#   trump              whole word, any capitalization
#   election*          word that starts with "election" (election, elections...)
#   supreme court      a phrase
#   senate + budget    both must appear in the headline
#   url:/sports/       the article address contains this
#   cat:Politics       the feed tagged the article with this category

def load_rules(path):
    if not path.exists():
        return []
    rules = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            rules.append(line)
    return rules


def term_regex(term):
    term = term.strip()
    star = term.endswith("*")
    body = re.escape(term.rstrip("*").strip())
    return re.compile(r"(?<!\w)" + body + (r"\w*" if star else r"(?!\w)"), re.I)


def matching_rule(rules, entry):
    """First rule that hides this entry, or None."""
    for rule in rules:
        low = rule.lower()
        if low.startswith("url:"):
            value = low[4:].strip()
            hit = bool(value) and value in entry["link"].lower()
        elif low.startswith("cat:"):
            value = low[4:].strip()
            hit = bool(value) and any(c.lower() == value for c in entry["cats"])
        else:
            terms = [t for t in rule.split("+") if t.strip()]
            hit = bool(terms) and all(term_regex(t).search(entry["title"]) for t in terms)
        if hit:
            return rule
    return None


# ---------- building the page ----------

def esc(s):
    return html.escape(s, quote=True)


def render(sources, results, now, rules=()):
    cutoff = now - timedelta(days=MAX_AGE_DAYS)
    items, problems, quiet = [], [], []
    for src, (entries, problem) in zip(sources, results):
        if problem:
            problems.append((src, problem))
            continue
        fresh = [e for e in entries if e["date"] and e["date"] >= cutoff]
        fresh.sort(key=lambda e: e["date"], reverse=True)
        if not fresh:
            quiet.append(src)
        for e in fresh[:MAX_PER_SOURCE]:
            items.append((src, e, matching_rule(rules, e)))
    items.sort(key=lambda p: p[1]["date"], reverse=True)

    present = {s["folder"] for s in sources}
    folders = [f for f in FOLDER_ORDER if f in present]
    folders += sorted(present - set(folders))  # any folder not in the order list goes last

    n_hidden = sum(1 for _, _, why in items if why)
    buttons = ['<button data-folder="all" class="on">All</button>'] + [
        f'<button data-folder="{esc(f)}">{esc(f.capitalize())}</button>' for f in folders]
    if rules:
        buttons.append(f'<button data-folder="hidden" class="quiet">Hidden {n_hidden}</button>')

    page_sources = [x for x in sources if x["type"] == "page" and x["site"].startswith(("http://", "https://"))]
    if page_sources:
        buttons.insert(len(buttons) - (1 if rules else 0), '<button data-folder="sites">Sites</button>')
    sites_html = "".join(
        f'<li><a href="{esc(x["site"])}" rel="noopener noreferrer">{esc(x["name"])}</a>'
        f'<div class="meta">{esc(urlparse(x["site"]).netloc.removeprefix("www."))}</div></li>'
        for x in page_sources)

    lis = []
    for src, e, why in items:
        iso = e["date"].isoformat()
        cats = f' · <span class="cats">{esc(", ".join(e["cats"][:3]))}</span>' if e["cats"] else ""
        reason = f' · <span class="why">hidden by: {esc(why)}</span>' if why else ""
        lis.append(
            f'<li data-folder="{esc(src["folder"])}" data-t="{iso}" data-hidden="{1 if why else 0}">'
            f'<a href="{esc(e["link"])}" rel="noopener noreferrer">{esc(e["title"])}</a>'
            f'<div class="meta"><span class="src">{esc(src["name"])}</span>{cats}{reason}</div></li>')

    prob_rows = "".join(f"<li><b>{esc(s['name'])}</b>: {esc(p)}</li>" for s, p in problems)
    quiet_rows = "".join(f"<li>{esc(s['name'])}</li>" for s in quiet)
    stamp = now.isoformat()

    return TEMPLATE.format(
        buttons="\n".join(buttons),
        items="\n".join(lis) or "<li class='empty'>No recent items.</li>",
        problems=prob_rows or "<li>None</li>",
        quiet=quiet_rows or "<li>None</li>",
        stamp=stamp,
        count=len(items) - n_hidden,
        sites=sites_html,
        icon=ICON_TAG if (HERE / "favicon.png").exists() else "",
    )


ICON_TAG = '<link rel="icon" type="image/png" href="favicon.png">'

TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>News</title>
{icon}
<style>
:root {{ --bg:#040F16; --bar:#040F16; --card:#001242; --line:#005E7C; --acc:#0094C6; --head:#C9DCE8; --btn:#ffffff; --src:#8696A2; --seen:#66737D; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--head); font:17px/1.5 -apple-system, system-ui, Georgia, serif; letter-spacing:.012em; -webkit-font-smoothing:antialiased; }}
main {{ max-width:720px; margin:0 auto; padding:0 16px 60px; }}
nav {{ position:sticky; top:0; background:var(--bar); margin:0 -16px; padding:10px 16px; border-bottom:1px solid var(--line); display:flex; flex-wrap:wrap; gap:5px; }}
nav button {{ font:inherit; font-size:13px; padding:5px 10px; border:1px solid var(--line); border-radius:999px; background:var(--card); color:var(--btn); cursor:pointer; }}
nav button.on {{ background:var(--acc); border-color:var(--acc); color:var(--bg); font-weight:600; }}
nav button.quiet {{ color:var(--src); }}
ul {{ list-style:none; margin:0; padding:0; }}
#feed li {{ padding:12px 0; border-bottom:1px solid #0b2230; }}
#feed li.day {{ padding:20px 0 6px; border:0; font-size:13px; letter-spacing:.06em; text-transform:uppercase; color:var(--acc); font-weight:600; }}
#feed a {{ color:var(--head); text-decoration:none; font-weight:400; }}
#feed a:visited {{ color:var(--seen); }}
#sites li {{ padding:14px 0; border-bottom:1px solid var(--card); }}
#sites a {{ color:var(--head); text-decoration:none; font-weight:600; font-size:18px; }}
.meta {{ font-size:13px; color:var(--src); margin-top:3px; }}
.why {{ color:var(--acc); }}
.hidden {{ display:none; }}
details {{ margin-top:30px; font-size:14px; color:var(--src); }}
footer {{ margin-top:24px; font-size:12px; color:var(--src); }}
</style></head><body><main>
<nav id="nav">
{buttons}
</nav>
<ul id="feed">
{items}
</ul>
<ul id="sites" class="hidden">
{sites}
</ul>
<details><summary>Sources with problems</summary><ul>{problems}</ul></details>
<details><summary>Sources with nothing new this week</summary><ul>{quiet}</ul></details>
<footer>{count} headlines. Updated <span id="stamp" data-t="{stamp}"></span>.</footer>
</main>
<script>
const fmtDay = new Intl.DateTimeFormat([], {{weekday:'long', month:'long', day:'numeric'}});
const items = [...document.querySelectorAll('#feed li[data-t]')];
const st = document.getElementById('stamp');
st.textContent = new Intl.DateTimeFormat([], {{dateStyle:'medium', timeStyle:'short'}}).format(new Date(st.dataset.t));

function show(folder) {{
  const isSites = folder === 'sites';
  document.getElementById('sites').classList.toggle('hidden', !isSites);
  document.getElementById('feed').classList.toggle('hidden', isSites);
  document.querySelectorAll('#feed li.day').forEach(d => d.remove());
  let lastDay = '';
  items.forEach(li => {{
    const isHidden = li.dataset.hidden === '1';
    const on = folder === 'hidden' ? isHidden : (!isHidden && (folder === 'all' || li.dataset.folder === folder));
    li.classList.toggle('hidden', !on);
    if (!on) return;
    const day = fmtDay.format(new Date(li.dataset.t));
    if (day !== lastDay) {{
      const h = document.createElement('li'); h.className = 'day'; h.textContent = day;
      li.before(h); lastDay = day;
    }}
  }});
  document.querySelectorAll('#nav button').forEach(b => b.classList.toggle('on', b.dataset.folder === folder));
  history.replaceState(null, '', folder === 'all' ? location.pathname : '#' + folder);
}}
document.getElementById('nav').addEventListener('click', e => {{
  if (e.target.dataset.folder) {{ show(e.target.dataset.folder); window.scrollTo(0, 0); }}
}});
show(decodeURIComponent(location.hash.slice(1)) || 'all');
</script></body></html>
"""


def main():
    sources = read_sources(CSV_PATH)
    started = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(load_source, sources))
    page = render(sources, results, datetime.now(timezone.utc), load_rules(FILTERS_PATH))
    OUT_PATH.parent.mkdir(exist_ok=True)
    OUT_PATH.write_text(page, encoding="utf-8")
    if (HERE / "favicon.png").exists():
        shutil.copy(HERE / "favicon.png", OUT_PATH.parent / "favicon.png")
    bad = sum(1 for _, p in results if p)
    print(f"{len(sources)} sources, {bad} with problems, {time.time()-started:.1f}s -> {OUT_PATH}")


if __name__ == "__main__":
    sys.exit(main())
