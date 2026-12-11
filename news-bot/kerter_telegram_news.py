#!/usr/bin/env python3
"""Kerter Telegram news fetcher.

Fetches recent sports news from real outlets and writes the newest
unposted candidates to telegram-news-candidates.json for the cron worker
(agent) to rewrite in its own words and post to @kerter_oficial.

Sources (verified 2026-11-27/28, direct-first since 2026-11-28):
- DIRECT homepages first, in this order: MARCA (marca.com), Mundo
  Deportivo (mundodeportivo.com), SPORT (sport.es), OneFootball
  (onefootball.com/es/inicio). The fetcher reads each outlet's own
  front page, takes the headline, link and image straight from its
  <article> blocks, and then the article's og:image for the full photo.
  This is why a story like the João Félix / MARCA one now arrives with
  its real photo instead of a bare Google News link with no image.
- ESPN news API (direct, English headlines).
- Mundo Deportivo RSS and Bolavip RSS "El Chiringuito" (direct feeds).
- Google News RSS LAST, only as a complement / fallback, mainly for
  AS: as.com blocks direct fetching with HTTP 403, so AS stories can
  only enter through Google News, and those links are JS redirects
  whose og:image cannot be fetched server-side, so they often have no
  photo. Candidates are therefore picked photo-first (see main()).
  (MARCA own RSS is stale since early Nov 2026, Sport.es RSS is
  blocked by its WAF, OneFootball and El Chiringuito publish no public
  RSS.)

Rules implemented here, never invent news:
- Only items actually returned by a source, with real link and date.
- No repeats: an item is dropped if its id was posted, or if its title
  is similar (token Jaccard >= 0.55) to a posted title or to another
  candidate already selected in this run. Same story from two outlets
  is published only once.
- Best photo: for each candidate, collect the RSS image and the
  article's og:image, download both, keep the largest (PIL dimensions),
  save it as news-<id>.jpg next to this script, square-cropped to
  1080x1080 (1:1, like Kendry's example photo, 2026-11-28) ONLY when
  the crop keeps the subject (aspect 0.67-1.5); if the photo is too
  wide or too tall to crop well, it is left in its original format
  (rule from Kendry 2026-11-28, Kimmich photo), and record it as
  image_best. If no usable image, image_best is "".

Usage:
  python3 kerter_telegram_news.py --candidates [--limit N] [--max-age-hours H]
  python3 kerter_telegram_news.py --mark-posted <id> [--message-id N] [--title "..."]
No posting happens here.
"""
import argparse, hashlib, html, io, json, re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import xml.etree.ElementTree as ET

import requests

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "telegram-news-state.json"
CANDIDATES_FILE = BASE / "telegram-news-candidates.json"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

ESPN_LEAGUES = [
    ("esp.1", "LaLiga", "soccer"), ("eng.1", "Premier League", "soccer"),
    ("uefa.champions", "Champions League", "soccer"),
    ("uefa.europa", "Europa League", "soccer"),
    ("ita.1", "Serie A", "soccer"), ("ger.1", "Bundesliga", "soccer"),
    ("fra.1", "Ligue 1", "soccer"), ("usa.1", "MLS", "soccer"),
    ("nba", "NBA", "basketball"),
]
RSS_FEEDS = [
    ("Mundo Deportivo", "https://www.mundodeportivo.com/rss/futbol.xml"),
    ("Mundo Deportivo", "https://www.mundodeportivo.com/rss/portada.xml"),
    ("El Chiringuito", "https://bolavip.com/rss/feed/el-chiringuito"),
]
GOOGLE_NEWS = "https://news.google.com/rss/search?q=f%C3%BAtbol&hl=es&gl=ES&ceid=ES:es"

EXCLUDE = ["portada", "game highlights", "transfer rumors", "nba buzz",
           "edición", "edicion", "cover story", "live blog", "en directo",
           "en vivo", "minuto a minuto"]
STOPWORDS = set("""el la los las un una unos unas de del en y a con por para que se su sus es son al lo como más pero sus este esta esto eso ese esa ante tras sobre entre cuando donde""".split())

def _clean(s):
    if not s:
        return ""
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    s = s.replace("]]>", "").replace("Leer más", "").replace("Leer mas", "")
    return re.sub(r"\s+", " ", s).strip()

def _parse_date(s):
    if not s:
        return None
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S GMT",
                "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            d = datetime.strptime(s.strip(), fmt)
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None

def _id_for(link, title):
    return hashlib.sha256(f"{link}|{title}".encode()).hexdigest()[:16]

def _tokens(title):
    words = re.findall(r"[a-záéíóúñ0-9]+", title.lower())
    return {w for w in words if w not in STOPWORDS and len(w) > 2}

def _similar(a, b):
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)

def _excluded(title):
    return any(k in title.lower() for k in EXCLUDE)

def fetch_espn():
    out = []
    for league, league_name, sport in ESPN_LEAGUES:
        url = ("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/news?limit=5"
               if sport == "basketball" else
               f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/news?limit=5")
        try:
            r = requests.get(url, headers=UA, timeout=20)
            if r.status_code != 200:
                continue
            for a in r.json().get("articles", []):
                if a.get("type") not in (None, "Story", "story"):
                    continue
                link = (a.get("links", {}).get("web") or {}).get("href") or ""
                imgs = a.get("images") or []
                out.append({
                    "id": f"espn-{a.get('id')}", "source": "ESPN",
                    "league": league_name,
                    "title": _clean(a.get("headline", "")),
                    "description": _clean(a.get("description", "")),
                    "link": link, "image": imgs[0].get("url") if imgs else "",
                    "published": a.get("published") or "", "espn_id": str(a.get("id") or ""),
                })
        except Exception as e:
            print(f"ESPN {league}: {e}", file=sys.stderr)
    return out

def fetch_rss():
    out = []
    ns = {"media": "http://search.yahoo.com/mrss/",
          "content": "http://purl.org/rss/1.0/modules/content/"}
    for source, url in RSS_FEEDS:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            if r.status_code != 200:
                print(f"RSS {source}: HTTP {r.status_code}", file=sys.stderr); continue
            root = ET.fromstring(r.content)
            for item in root.findall(".//item")[:8]:
                title = _clean(item.findtext("title"))
                link = _clean(item.findtext("link"))
                desc = _clean(item.findtext("description"))
                enc = item.find("content:encoded", ns)
                if enc is not None and enc.text:
                    desc = _clean(enc.text)[:600] or desc
                pub = _clean(item.findtext("pubDate"))
                img = ""
                m = item.find("media:content", ns)
                if m is not None:
                    img = m.get("url") or ""
                if not img:
                    en = item.find("enclosure")
                    if en is not None:
                        img = en.get("url") or ""
                if title and link:
                    out.append({
                        "id": f"rss-{_id_for(link, title)}", "source": source,
                        "league": "", "title": title, "description": desc,
                        "link": link, "image": img, "published": pub, "espn_id": "",
                    })
        except Exception as e:
            print(f"RSS {source}: {e}", file=sys.stderr)
    return out

DIRECT_SITES = [
    ("MARCA", "https://www.marca.com/", "https://www.marca.com"),
    ("Mundo Deportivo", "https://www.mundodeportivo.com/", "https://www.mundodeportivo.com"),
    ("SPORT", "https://www.sport.es/es/", "https://www.sport.es"),
    ("OneFootball", "https://onefootball.com/es/inicio", "https://onefootball.com"),
]
DIRECT_PATHS = ("/futbol", "/baloncesto", "/deportes", "/noticias")
DIRECT_SKIP = ("resultados", "videos", "galeria", "directo", "apuestas",
               "betting", "/competicion", "/equipo", "/partidos")

def _block_image(block):
    """Largest srcset candidate, else img src; skip logos/sprites."""
    urls = []
    for srcset in re.findall(r'srcset="([^"]+)"', block):
        for part in srcset.split(","):
            bits = part.strip().split()
            if not bits:
                continue
            w = 0
            if len(bits) > 1 and bits[1].endswith("w"):
                try:
                    w = int(bits[1][:-1])
                except ValueError:
                    pass
            urls.append((w, bits[0]))
    for src in re.findall(r'<img[^>]+src="([^"]+)"', block):
        urls.append((0, src))
    urls = [(w, u) for w, u in urls
            if u and "logo" not in u.lower() and "sprite" not in u.lower()]
    if not urls:
        return ""
    urls.sort(key=lambda x: x[0], reverse=True)
    return html.unescape(urls[0][1])

def _block_title(block):
    for h in re.findall(r'<h[123][^>]*>(.*?)</h[123]>', block, re.S):
        t = _clean(h)
        if len(t) >= 15:
            return t
    for t in re.findall(r'<a[^>]+title=["\']([^"\']+)["\']', block):
        t = _clean(t)
        if len(t) >= 15:
            return t
    for alt in re.findall(r'<img[^>]+alt=["\']([^"\']+)["\']', block):
        t = _clean(alt)
        t = re.sub(r'^Imagen de vista previa para\s+', '', t)
        if len(t) >= 15:
            return t
    return ""

def fetch_direct():
    """Read each outlet's own front page directly (no Google in between).

    Verified 2026-11-28: MARCA, Mundo Deportivo, SPORT and OneFootball
    homepages all return 200 with <article> blocks carrying the real
    headline, link and image. AS returns HTTP 403 to direct fetches,
    so it stays on the Google News fallback. Front-page items are
    today's news, so published is set to now.
    """
    from urllib.parse import urljoin
    out = []
    for source, url, base in DIRECT_SITES:
        try:
            r = requests.get(url, headers=UA, timeout=20)
            if r.status_code != 200:
                print(f"Directo {source}: HTTP {r.status_code}", file=sys.stderr)
                continue
            blocks = re.findall(r'<article[^>]*>(.*?)</article>', r.text, re.S)
            seen, n = set(), 0
            for block in blocks:
                if n >= 8:
                    break
                link = ""
                for href in re.findall(r'href="([^"]+)"', block):
                    full = urljoin(base, href)
                    if not full.startswith(base):
                        continue
                    path = full[len(base):]
                    if not any(p in path for p in DIRECT_PATHS):
                        continue
                    if any(s in path.lower() for s in DIRECT_SKIP):
                        continue
                    link = full
                    break
                if not link or link in seen:
                    continue
                title = _block_title(block)
                if not title or len(title) < 15:
                    continue
                seen.add(link)
                n += 1
                out.append({
                    "id": f"direct-{_id_for(link, title)}", "source": source,
                    "league": "", "title": title, "description": "",
                    "link": link, "image": _block_image(block),
                    "published": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "espn_id": "",
                })
            print(f"Directo {source}: {n} titulares", file=sys.stderr)
        except Exception as e:
            print(f"Directo {source}: {e}", file=sys.stderr)
    return out

def fetch_google_news():
    """Google News aggregates AS, MARCA, SPORT, OneFootball, MD, etc."""
    out = []
    try:
        r = requests.get(GOOGLE_NEWS, headers=UA, timeout=20)
        if r.status_code != 200:
            print(f"Google News: HTTP {r.status_code}", file=sys.stderr); return out
        root = ET.fromstring(r.content)
        for item in root.findall(".//item")[:15]:
            raw = _clean(item.findtext("title"))
            if " - " in raw:
                title, src = raw.rsplit(" - ", 1)
            else:
                title, src = raw, ""
            src_el = item.find("source")
            if src_el is not None and src_el.text:
                src = _clean(src_el.text)
            link = _clean(item.findtext("link"))
            pub = _clean(item.findtext("pubDate"))
            if title and link:
                out.append({
                    "id": f"gn-{_id_for(link, title)}", "source": src or "Google News",
                    "league": "", "title": title, "description": "",
                    "link": link, "image": "", "published": pub, "espn_id": "",
                })
    except Exception as e:
        print(f"Google News: {e}", file=sys.stderr)
    return out

def _og_image(url):
    """og:image / twitter:image of the article page (follows redirects)."""
    try:
        r = requests.get(url, headers=UA, timeout=20)
        if r.status_code != 200 or "text/html" not in r.headers.get("Content-Type", ""):
            return ""
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                      r.text) or re.search(
                      r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                      r.text)
        if not m:
            m = re.search(r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)', r.text)
        return html.unescape(m.group(1)) if m else ""
    except Exception:
        return ""

def _square_crop(path):
    """Recorta la foto a cuadrada 1:1 (1080x1080), como la foto de
    ejemplo de Kendry: el jugador centrado, sin bandas ni texto.
    Regla de Kendry (2026-11-28, foto de Kimmich): si la foto es
    demasiado panorámica o vertical para recortarla bien (aspecto
    fuera de 0.67-1.5, p. ej. 1200x675), NO se recorta: se deja
    original, porque el recorte al centro corta a los protagonistas
    de los bordes. Devuelve True si recortó, False si la dejó tal cual."""
    from PIL import Image
    try:
        im = Image.open(path).convert("RGB")
        aspect = im.width / im.height
        if aspect < 0.67 or aspect > 1.5:
            return False
        side = min(im.width, im.height)
        left, top = (im.width - side) // 2, (im.height - side) // 2
        im = im.crop((left, top, left + side, top + side))
        im = im.resize((1080, 1080), Image.LANCZOS)
        im.save(path, "JPEG", quality=88)
        return True
    except Exception:
        return False


def fetch_best_image(item):
    """Download image candidates, keep the largest by pixels, and
    square-crop it to 1080x1080. Returns local path or ''."""
    from PIL import Image
    urls = [u for u in [item.get("image", ""), _og_image(item["link"])] if u]
    best, best_area = "", 0
    seen = set()
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        try:
            r = requests.get(u, headers=UA, timeout=20)
            if r.status_code != 200 or len(r.content) < 10000:
                continue
            im = Image.open(io.BytesIO(r.content))
            im.verify()
            im = Image.open(io.BytesIO(r.content))
            area = im.width * im.height
            if im.width < 500:
                continue
            if area > best_area:
                best_area = area
                path = BASE / f"news-{item['id']}.jpg"
                path.write_bytes(r.content)
                _square_crop(path)
                best = str(path)
        except Exception:
            continue
    return best

def fetch_full_text(item):
    if item.get("espn_id"):
        try:
            r = requests.get(
                f"https://content.core.api.espn.com/v1/sports/news/{item['espn_id']}",
                headers=UA, timeout=20)
            if r.status_code == 200:
                story = (r.json().get("headlines") or [{}])[0].get("story") or ""
                return _clean(story)[:1200]
        except Exception:
            pass
    if item.get("link"):
        try:
            r = requests.get(f"https://r.jina.ai/{item['link']}", headers=UA, timeout=25)
            if r.status_code == 200:
                return _clean(r.text)[:1200]
        except Exception:
            pass
    return item.get("description", "")

def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}
    return {}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", action="store_true")
    ap.add_argument("--mark-posted", default="")
    ap.add_argument("--message-id", type=int, default=0)
    ap.add_argument("--title", default="")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--max-age-hours", type=int, default=12)
    args = ap.parse_args()

    if args.mark_posted:
        st = load_state()
        st.setdefault("posted", {})[args.mark_posted] = {
            "message_id": args.message_id,
            "posted_at": datetime.now(timezone.utc).isoformat(),
        }
        if args.title:
            titles = st.setdefault("posted_titles", [])
            if args.title not in titles:
                titles.append(args.title)
        STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2))
        print(f"marked posted: {args.mark_posted} -> {args.message_id}")
        return

    state = load_state()
    posted = set((state.get("posted") or {}).keys())
    posted_titles = state.get("posted_titles") or []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=args.max_age_hours)

    # Direct homepages first, then direct feeds/API, Google News last:
    # it only fills the slots the direct sources did not.
    items = fetch_direct() + fetch_rss() + fetch_espn() + fetch_google_news()
    seen, fresh = set(), []
    for it in items:
        if it["id"] in posted or it["id"] in seen:
            continue
        seen.add(it["id"])
        d = _parse_date(it["published"])
        it["_dt"] = d.isoformat() if d else ""
        if d and d < cutoff:
            continue
        if not it["title"] or _excluded(it["title"]):
            continue
        if any(_similar(it["title"], t) >= 0.55 for t in posted_titles):
            continue  # same story already posted from another outlet
        fresh.append(it)

    fresh.sort(key=lambda x: x["_dt"], reverse=True)
    # Round-robin by source so the top candidates are not all from one
    # outlet: all direct front-page items share the same timestamp.
    _grouped, _order = {}, []
    for _it in fresh:
        if _it["source"] not in _grouped:
            _grouped[_it["source"]] = []
            _order.append(_it["source"])
        _grouped[_it["source"]].append(_it)
    fresh = [_grouped[_src][_i] for _i in range(max(len(_v) for _v in _grouped.values()))
             for _src in _order if _i < len(_grouped[_src])]
    # Two passes: first only candidates that end up WITH a photo, then
    # fill any remaining slots with photo-less items, so an important
    # story is not lost, but a text-only item never displaces one with
    # a photo (that is what happened with the João Félix / MARCA story).
    cands, chosen_titles = [], []
    for require_photo in (True, False):
        for it in fresh:
            if len(cands) >= args.limit:
                break
            if any(_similar(it["title"], t) >= 0.55 for t in chosen_titles):
                continue  # duplicate of a candidate already chosen this run
            if "_done" not in it:
                it["full_text"] = fetch_full_text(it)
                it["image_best"] = fetch_best_image(it)
                it["_done"] = True
            if require_photo and not it["image_best"]:
                continue
            chosen_titles.append(it["title"])
            it.pop("_dt", None)
            it.pop("_done", None)
            cands.append(it)
        if len(cands) >= args.limit:
            break
    CANDIDATES_FILE.write_text(
        json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(),
                    "candidates": cands}, ensure_ascii=False, indent=2))
    print(f"{len(cands)} candidates -> {CANDIDATES_FILE}")
    for c in cands:
        print(f"- [{c['source']}] {c['published']} {c['title']} | foto: {c['image_best'] or 'sin foto'}")

if __name__ == "__main__":
    main()
