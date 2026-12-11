#!/usr/bin/env python3
"""Kerter external news bot for Telegram.

Runs on GitHub Actions (see .github/workflows/kerter-news.yml), no Muse
agent involved, so it costs the user zero Muse tokens.

Pipeline (one run):
  1. kerter_telegram_news.py --candidates already ran and wrote
     telegram-news-candidates.json (real news, direct sources first).
  2. This script selects at most 2 candidates with strict rules.
  3. Each selected story is rewritten in Spanish in the Fabrizio Romano
     style by Gemini (free tier, model gemini-3.5-flash-lite).
  4. The rewritten text is published to @kerter_oficial with its photo.
  5. Published stories are marked posted in telegram-news-state.json.

Secrets come only from the environment, never from files or chat:
  GEMINI_API_KEY      Gemini API key (Google AI Studio, free tier)
  TELEGRAM_BOT_TOKEN  bot token from BotFather (@kerter_partidos_bot)
  DRY_RUN             "true" (default) prints what would be published
                      and publishes nothing; "false" publishes for real
  GEMINI_MODEL        optional, default gemini-3.5-flash-lite

Selection rules (encoded from the Kerter news workflow):
  - Photo-first: a story without a photo is never published.
  - Never repeat: skip ids already posted and titles similar (>= 0.55
    token Jaccard) to a posted title or to another story selected
    in this run.
  - Skip hard topics: farandula/fashion (Met Gala), politics
    (Puigdemont), covers, rumor roundups, videos, opinion.
  - Rotate sources: at most one story per outlet per run when
    possible, so two stories from the same outlet are a last resort.
  - At most 2 stories per run. If nothing new and important, publish
    nothing and exit 0.

Rewrite rules (encoded in the Gemini prompt, validated after):
  - 2-3 short paragraphs, EACH starting with ONE emoji only
    (protagonist/club country flag, or thematic 🗂️ 💰 🏥 ⚽).
    Never an emoji mid-sentence or at the end.
  - Headline starts with one emoji, no emoji inside it.
  - NO links at all. Footer lines: "🔗 Fuente: <name>" and
    "👉 @kerter_oficial".
  - Total caption at most 1024 characters (Telegram photo limit).
  - Only facts from the source text. Never invent scores, dates
    or quotes.
"""
import json
import mimetypes
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kerter_telegram_news as fetcher

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "telegram-news-state.json")
CANDIDATES_FILE = os.path.join(BASE, "telegram-news-candidates.json")
FETCHER = os.path.join(BASE, "kerter_telegram_news.py")

CHAT_ID = "@kerter_oficial"
MAX_PER_RUN = 2
MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() in ("1", "true", "yes")
TELEGRAM_API = "https://api.telegram.org/bot"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

# Hard skip: topics that are not sports news. Learned the hard way:
# a Met Gala story and a Puigdemont politics story were published by
# mistake before and had to be deleted from the channel.
HARD_SKIP = [
    "met gala", "alfombra roja", "pasarela", "farándula", "farandula",
    "puigdemont", "elecciones", "congreso de los diputados", "parlamento",
    "semana de la moda", "moda", "desfile",
]

REWRITE_PROMPT = """Eres el redactor de Kerter, un medio deportivo en español. Reescribe la siguiente noticia con tus propias palabras, sin copiar el texto original. No inventes datos: usa solo los hechos del texto fuente. Si un dato no está en el texto, no lo pongas.

REGLAS DE FORMATO (estilo Fabrizio Romano, obligatorias):
- El texto se divide en 2-3 párrafos cortos.
- CADA párrafo empieza con UN solo emoji: la bandera del país del protagonista o del club, o un emoji temático (🗂️ negociaciones, 💰 dinero, 🏥 lesión, ⚽ partido). Nunca pongas emojis en medio de una frase ni al final.
- El titular es la primera línea y también empieza con su emoji (bandera o 📰), sin emojis dentro.
- NO pongas ningún enlace. Ni el de la fuente ni ningún otro.
- Al final, en dos líneas separadas: "🔗 Fuente: {source}" y "👉 @kerter_oficial".
- El texto total debe caber en la leyenda de una foto de Telegram (máximo 1024 caracteres).
- Escribe en español.

TEXTO FUENTE:
Título: {title}
Fuente: {source}
{source_text}
"""


def log(msg):
    print(f"[news-bot] {msg}", flush=True)


def _hard_skip(item):
    hay = f"{item.get('title', '')} {item.get('description', '')}".lower()
    return any(k in hay for k in HARD_SKIP)


def select(candidates, state):
    """Strict selection. Returns at most MAX_PER_RUN candidates."""
    posted = set((state.get("posted") or {}).keys())
    posted_titles = state.get("posted_titles") or []
    chosen, chosen_titles = [], []
    by_source = {}
    for it in candidates:
        if it.get("id") in posted:
            continue
        if _hard_skip(it):
            log(f"skip (tema no deportivo): {it.get('title', '')[:80]}")
            continue
        if not it.get("image_best") or not os.path.exists(it.get("image_best", "")):
            continue  # photo-first: no photo, no publish
        if any(fetcher._similar(it["title"], t) >= 0.55 for t in posted_titles):
            log(f"skip (ya publicado con otro titular): {it.get('title', '')[:80]}")
            continue
        if any(fetcher._similar(it["title"], t) >= 0.55 for t in chosen_titles):
            continue
        by_source.setdefault(it.get("source", "?"), []).append(it)
    # Round-robin by source so the two stories rarely share an outlet.
    sources = sorted(by_source)
    i = 0
    while len(chosen) < MAX_PER_RUN and any(by_source.values()):
        for src in sources:
            if len(chosen) >= MAX_PER_RUN:
                break
            if by_source.get(src):
                it = by_source[src].pop(0)
                if any(fetcher._similar(it["title"], t) >= 0.55 for t in chosen_titles):
                    continue
                chosen.append(it)
                chosen_titles.append(it["title"])
        i += 1
        if i > 10:
            break
    return chosen


def article_text(item):
    """Paragraph text of the article page, or the fetcher text, or ''."""
    text = (item.get("full_text") or "").strip()
    if len(text) >= 200:
        return text[:1500]
    link = item.get("link") or ""
    if link:
        try:
            req = urllib.request.Request(link, headers=UA, method="GET")
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200:
                    html = r.read().decode("utf-8", "ignore")
                    paras = re.findall(r"<p[^>]*>(.*?)</p>", html, re.S)
                    clean = [fetcher._clean(p) for p in paras]
                    clean = [p for p in clean if len(p) > 60]
                    text = " ".join(clean)[:1500]
        except Exception as e:
            log(f"article text failed for {link[:60]}: {e}")
    if not text:
        text = (item.get("description") or "").strip()
    return text


def gemini_rewrite(item, source_text):
    """Rewrite one story with Gemini. Returns the caption text or ''."""
    key = os.environ.get("GEMINI_API_KEY", "")
    if not key:
        log("GEMINI_API_KEY not set, cannot rewrite")
        return ""
    prompt = REWRITE_PROMPT.format(
        source=item.get("source", ""),
        title=item.get("title", ""),
        source_text=source_text or "(sin texto adicional: usa solo el titular)",
    )
    url = (os.environ.get("GEMINI_BASE_URL",
                         "https://generativelanguage.googleapis.com/v1beta")
           + f"/models/{MODEL}:generateContent")
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7},
    }).encode("utf-8")
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={"Content-Type": "application/json",
                         "x-goog-api-key": key},
                method="POST")
            with urllib.request.urlopen(req, timeout=90) as r:
                out = json.loads(r.read())
            text = out["candidates"][0]["content"]["parts"][0]["text"].strip()
            return text
        except urllib.error.HTTPError as e:
            log(f"Gemini HTTP {e.code} (attempt {attempt}): {e.read()[:200]!r}")
            if e.code in (429, 500, 502, 503) and attempt == 1:
                time.sleep(20)
                continue
            return ""
        except Exception as e:
            log(f"Gemini error (attempt {attempt}): {e}")
            if attempt == 1:
                time.sleep(20)
                continue
            return ""
    return ""


def _valid_caption(text, source):
    """Validate the Romano format before anything is published."""
    problems = []
    if not text:
        problems.append("empty")
    if len(text) > 1024:
        problems.append(f"too long ({len(text)} chars)")
    if "http://" in text or "https://" in text or "www." in text:
        problems.append("contains a link")
    if f"🔗 Fuente: {source}" not in text:
        problems.append("missing source footer")
    if "👉 @kerter_oficial" not in text:
        problems.append("missing channel footer")
    paras = [p for p in text.split("\n") if p.strip()]
    emoji_start = re.compile(
        "^([\U0001F1E6-\U0001F1FF]{2}|[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF])")
    for p in paras:
        if p.startswith(("🔗", "👉")):
            continue
        if not emoji_start.match(p):
            problems.append(f"paragraph without leading emoji: {p[:40]!r}")
            break
    return problems


def telegram_call(method, payload=None, photo_path=None):
    """Call the Telegram Bot API. Token comes only from the env."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set")
    url = f"{TELEGRAM_API}{token}/{method}"
    if photo_path:
        boundary = uuid.uuid4().hex
        body = b""
        for name, value in payload.items():
            body += f"--{boundary}\r\n".encode()
            body += (f'Content-Disposition: form-data; name="{name}"\r\n\r\n').encode()
            body += f"{value}\r\n".encode()
        ctype = mimetypes.guess_type(photo_path)[0] or "image/jpeg"
        with open(photo_path, "rb") as f:
            file_bytes = f.read()
        body += f"--{boundary}\r\n".encode()
        body += (f'Content-Disposition: form-data; name="photo"; '
                 f'filename="{os.path.basename(photo_path)}"\r\n'
                 f"Content-Type: {ctype}\r\n\r\n").encode()
        body += file_bytes + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST")
    else:
        data = json.dumps(payload).encode("utf-8") if payload else None
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def publish(item, caption):
    """Publish one story. Returns the Telegram message_id."""
    photo = item.get("image_best") or ""
    if photo and os.path.exists(photo):
        out = telegram_call("sendPhoto",
                            {"chat_id": CHAT_ID, "caption": caption},
                            photo_path=photo)
    else:
        out = telegram_call("sendMessage",
                            {"chat_id": CHAT_ID, "text": caption})
    if not out.get("ok"):
        raise RuntimeError(f"Telegram error: {out}")
    return out["result"]["message_id"]


def mark_posted(item, message_id):
    subprocess.run(
        [sys.executable, FETCHER, "--mark-posted", item["id"],
         "--message-id", str(message_id), "--title", item.get("title", "")],
        check=True, cwd=BASE)


def main():
    log(f"dry_run={DRY_RUN} model={MODEL}")
    if not os.path.exists(CANDIDATES_FILE):
        log("no candidates file, nothing to do")
        print(json.dumps({"published": [], "skipped": "no candidates file"}))
        return
    candidates = json.loads(open(CANDIDATES_FILE, encoding="utf-8").read()).get("candidates", [])
    state = json.loads(open(STATE_FILE, encoding="utf-8").read()) if os.path.exists(STATE_FILE) else {}
    selected = select(candidates, state)
    log(f"{len(candidates)} candidates, {len(selected)} selected")
    published = []
    for item in selected:
        src_text = article_text(item)
        caption = gemini_rewrite(item, src_text)
        problems = _valid_caption(caption, item.get("source", ""))
        if problems:
            log(f"rewrite rejected for {item['id']}: {problems}")
            continue
        if DRY_RUN:
            print("=" * 60)
            print(f"DRY-RUN WOULD PUBLISH [{item['source']}] {item['title']}")
            print(f"photo: {item.get('image_best')}")
            print("-" * 60)
            print(caption)
            print("=" * 60)
            continue
        try:
            msg_id = publish(item, caption)
        except Exception as e:
            log(f"publish failed for {item['id']}: {e}")
            continue
        mark_posted(item, msg_id)
        published.append({"id": item["id"], "message_id": msg_id,
                          "title": item.get("title", "")})
        log(f"published {item['id']} -> message {msg_id}")
    print(json.dumps({"published": published, "dry_run": DRY_RUN}, ensure_ascii=False))


if __name__ == "__main__":
    main()
