"""Vesnik: fetch the latest articles from several Serbian news sites,
summarize each one in 2-3 sentences in Serbian, and build a static page in
docs/ for GitHub Pages.

Run:  python masina_news.py
Env:  ANTHROPIC_API_KEY  (optional; without it, summaries are the article's first sentences)
      CLAUDE_MODEL       (optional; defaults to claude-haiku-5-5)

To add a news site: write a fetch_<name>() function that returns a list of
article dicts (see fetch_masina / fetch_studenti), then add it to SOURCES.
"""

import html
import json
import os
import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------- settings ---
MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")
TZ = ZoneInfo("Europe/Belgrade")
DAYS_TO_KEEP = 7          # how many days of news to keep and show
MAX_NEW_PER_SOURCE = 25   # safety limit on article pages fetched per run, per site
USER_AGENT = "masina-news-digest/1.0 (personal news summary)"

ROOT = Path(__file__).parent
DATA_FILE = ROOT / "data" / "articles.json"
TEMPLATE_FILE = ROOT / "templates" / "page.html"
OUTPUT_FILE = ROOT / "docs" / "index.html"

PROMPT = (
    "Sažmi sledeći novinski članak u 2 do 3 kratke rečenice na srpskom jeziku "
    "(latinica). Navedi samo najvažnije činjenice: ko, šta, gde i zašto. "
    "Ne dodaj uvod, naslov ni komentar, samo sažetak.\n\n"
    "Naslov: {title}\n\nTekst:\n{text}"
)

SERBIAN_DAYS = ["ponedeljak", "utorak", "sreda", "četvrtak", "petak", "subota", "nedelja"]
SERBIAN_MONTHS = ["januar", "februar", "mart", "april", "maj", "jun", "jul",
                  "avgust", "septembar", "oktobar", "novembar", "decembar"]

session = requests.Session()
session.headers["User-Agent"] = USER_AGENT


# ------------------------------------------------------------------ helpers ---
def get_soup(url: str) -> BeautifulSoup:
    resp = session.get(url, timeout=30)
    resp.raise_for_status()
    return BeautifulSoup(resp.content, "html.parser")  # bytes: parser reads the page's own charset


def paragraphs_text(container) -> str:
    if container is None:
        return ""
    parts = [el.get_text(" ", strip=True) for el in container.find_all(["p", "li"])]
    return "\n".join(p for p in parts if p and p != "Pročitajte ceo tekst")


def first_sentences(text: str, n: int = 3, max_chars: int = 450) -> str:
    """Free fallback summary: the first n sentences of the text."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    out = ""
    for s in sentences[:n]:
        if out and len(out) + len(s) > max_chars:
            break
        out = f"{out} {s}".strip()
    return out


# ------------------------------------------------------------------ sources ---
# Each fetch_* function gets (known_urls, cutoff) and returns new articles as
# dicts with: url, title, published (datetime), text, and optionally
# author, categories, image.

def fetch_masina(known: set, cutoff: datetime) -> list:
    """masina.rs has an RSS feed; the feed has excerpts, so we open each page for the full text."""
    resp = session.get("https://www.masina.rs/feed/", timeout=30)
    resp.raise_for_status()
    feed = feedparser.parse(resp.content)
    out = []
    for entry in feed.entries:
        if entry.link in known:
            continue
        published = parsedate_to_datetime(entry.published).astimezone(TZ)
        if published < cutoff:
            continue
        try:
            text = paragraphs_text(get_soup(entry.link).select_one(".entry-content"))
        except requests.RequestException as e:
            print(f"  could not fetch page ({e}); using feed excerpt")
            text = ""
        if not text:
            raw = entry.get("content", [{}])[0].get("value", "") or entry.get("summary", "")
            text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
        out.append({
            "url": entry.link,
            "title": html.unescape(entry.title).strip(),
            "published": published,
            "text": text,
            "author": entry.get("author", ""),
            "categories": [t.term for t in entry.get("tags", [])][:3],
            "image": next((m.get("url") for m in entry.get("media_content", []) if m.get("url")), None),
        })
        if len(out) >= MAX_NEW_PER_SOURCE:
            break
    return out


def studenti_time(value: str) -> datetime:
    """studenti.org.rs writes Belgrade local time but labels it UTC ("...Z").
    E.g. a post made at 21:58 in Belgrade says 21:58Z, so we drop the Z and read it as Belgrade time."""
    return datetime.fromisoformat(value.rstrip("Z").split("+")[0]).replace(tzinfo=TZ)


def fetch_studenti(known: set, cutoff: datetime) -> list:
    """studenti.org.rs has no feed; we read the news list page (Latin-script version)."""
    base = "https://studenti.org.rs/sr-lat/vesti/"
    listing = get_soup(base)

    # Collect unique article links, with the date shown in the list when there is one.
    candidates = {}
    for a in listing.find_all("a", href=True):
        href = a["href"]
        if not href.startswith("/sr-lat/vesti/") or href.rstrip("/") == "/sr-lat/vesti":
            continue
        url = urljoin(base, href)
        t = a.find("time", attrs={"datetime": True})
        if url not in candidates or (candidates[url] is None and t):
            candidates[url] = t["datetime"] if t else None

    out = []
    for url, dt in candidates.items():
        if url in known:
            continue
        if dt and studenti_time(dt) < cutoff:
            continue
        try:
            page = get_soup(url)
        except requests.RequestException as e:
            print(f"  could not fetch {url} ({e})")
            continue
        article = page.select_one("main article")
        time_tag = page.select_one("main time[datetime]")
        dt = dt or (time_tag["datetime"] if time_tag else None)
        if not dt:
            continue
        published = studenti_time(dt)
        if published < cutoff:
            continue
        h1 = page.select_one("main h1")
        og_title = page.find("meta", property="og:title")
        title = h1.get_text(" ", strip=True) if h1 else (
            og_title["content"].split(" | ")[0] if og_title else url)
        og_image = page.find("meta", property="og:image")
        out.append({
            "url": url,
            "title": title,
            "published": published,
            "text": paragraphs_text(article),
            "image": og_image["content"] if og_image else None,
        })
        if len(out) >= MAX_NEW_PER_SOURCE:
            break
    return out


# key -> display name, site link, fetch function.
# The badge color for each key is set in docs/style.css (.src-<key>).
SOURCES = {
    "masina":   {"name": "Mašina",             "site": "https://www.masina.rs/",   "fetch": fetch_masina},
    "studenti": {"name": "Studenti pobeđuju",  "site": "https://studenti.org.rs/", "fetch": fetch_studenti},
}


# ------------------------------------------------------------------ storage ---
def load_articles() -> dict:
    if not DATA_FILE.exists():
        return {}
    articles = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    for a in articles.values():
        a.setdefault("source", "masina")   # articles saved before sources existed
    return articles


def save_articles(articles: dict) -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    DATA_FILE.write_text(json.dumps(articles, ensure_ascii=False, indent=2), encoding="utf-8")


# -------------------------------------------------------------- summarizing ---
def make_summarizer():
    """Return a summarize(title, text) function: Claude if a key is set, else fallback."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set: using first-sentences summaries.")
        return lambda title, text: first_sentences(text)

    import anthropic
    client = anthropic.Anthropic()

    def summarize(title: str, text: str) -> str:
        try:
            response = client.messages.create(
                model=MODEL,
                max_tokens=2000,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": PROMPT.format(title=title, text=text)}],
            )
        except anthropic.APIError as e:
            print(f"  Claude error ({type(e).__name__}): {e}; using fallback")
            return first_sentences(text)
        if response.stop_reason == "refusal":
            print("  Claude declined to summarize; using fallback")
            return first_sentences(text)
        summary = "".join(b.text for b in response.content if b.type == "text").strip()
        return summary or first_sentences(text)

    return summarize


# --------------------------------------------------------------- main steps ---
def update(articles: dict) -> int:
    """Fetch every source and add articles we haven't seen. Returns count added."""
    summarize = make_summarizer()
    cutoff = datetime.now(TZ) - timedelta(days=DAYS_TO_KEEP)
    known = set(articles)
    added = 0

    for key, src in SOURCES.items():
        print(f"== {src['name']}")
        try:
            new_items = src["fetch"](known, cutoff)
        except Exception as e:  # one broken site must not stop the others
            print(f"  FAILED: {type(e).__name__}: {e}")
            continue
        for item in new_items:
            print(f"New: {item['title']}")
            text = item.pop("text", "")
            articles[item["url"]] = {
                "source": key,
                "title": item["title"],
                "url": item["url"],
                "author": item.get("author", ""),
                "published": item["published"].isoformat(),
                "categories": item.get("categories", []),
                "image": item.get("image"),
                "summary": summarize(item["title"], text) if text else "",
            }
            added += 1

    for url in [u for u, a in articles.items() if datetime.fromisoformat(a["published"]) < cutoff]:
        del articles[url]
    return added


def day_label(day, today) -> str:
    if day == today:
        prefix = "Danas"
    elif day == today - timedelta(days=1):
        prefix = "Juče"
    else:
        prefix = SERBIAN_DAYS[day.weekday()].capitalize()
    return f"{prefix}, {day.day}. {SERBIAN_MONTHS[day.month - 1]}"


def render(articles: dict) -> None:
    """Write docs/index.html from templates/page.html."""
    esc = html.escape
    now = datetime.now(TZ)
    today = now.date()
    by_day: dict = {}
    for a in sorted(articles.values(), key=lambda a: a["published"], reverse=True):
        by_day.setdefault(datetime.fromisoformat(a["published"]).date(), []).append(a)

    sections = []
    for day, items in by_day.items():
        cards = []
        for a in items:
            src = SOURCES.get(a["source"], {"name": a["source"]})
            t = datetime.fromisoformat(a["published"]).strftime("%H:%M")
            tags = "".join(f'<span class="tag">{esc(c)}</span>' for c in a["categories"])
            img = f'<img src="{esc(a["image"])}" alt="" loading="lazy">' if a.get("image") else ""
            author = f'<div class="author">{esc(a["author"])}</div>' if a.get("author") else ""
            cards.append(f"""
      <article class="card src-{esc(a['source'])}" data-source="{esc(a['source'])}">
        {img}
        <div class="card-body">
          <div class="meta"><span class="source">{esc(src['name'])}</span><time>{t}</time>{tags}</div>
          <h3><a href="{esc(a['url'])}" target="_blank" rel="noopener">{esc(a['title'])}</a></h3>
          <p>{esc(a['summary'])}</p>
          {author}
        </div>
      </article>""")
        open_attr = " open" if day == today or not sections else ""
        sections.append(
            f'<details class="day"{open_attr}><summary>{day_label(day, today)} '
            f'<span class="count">{len(items)}</span></summary>{"".join(cards)}\n    </details>'
        )

    filters = '<button class="active" data-filter="all">Sve</button>' + "".join(
        f'<button class="src-{k}" data-filter="{k}">{esc(s["name"])}</button>' for k, s in SOURCES.items())
    source_links = " · ".join(
        f'<a href="{s["site"]}" target="_blank" rel="noopener">{esc(s["name"])}</a>' for s in SOURCES.values())

    content = "\n    ".join(sections) or '<p class="empty">Još nema vesti.</p>'
    page = TEMPLATE_FILE.read_text(encoding="utf-8")
    page = (page.replace("{{CONTENT}}", content)
                .replace("{{FILTERS}}", filters)
                .replace("{{SOURCES}}", source_links)
                .replace("{{UPDATED}}", now.strftime("%d.%m.%Y. %H:%M")))
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(page, encoding="utf-8")


def main() -> None:
    articles = load_articles()
    added = update(articles)
    save_articles(articles)
    render(articles)
    print(f"Done: {added} new article(s), {len(articles)} total.")


if __name__ == "__main__":
    main()
