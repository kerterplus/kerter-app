# Kerter news bot (external, no Muse tokens)

Publishes sports news to the Telegram channel `@kerter_oficial` from
GitHub Actions, once an hour. It replaces the Muse cron
`kerter-telegram-noticias`, which keeps running until this bot is
verified and Kendry approves the handover.

## How it works

1. `kerter_telegram_news.py --candidates` fetches real, recent news
   direct from MARCA, Mundo Deportivo, SPORT and OneFootball first,
   then ESPN API, Mundo Deportivo RSS and El Chiringuito via Bolavip,
   Google News last. It writes `telegram-news-candidates.json` with
   title, link, photo and the best photo already downloaded as
   `image_best`.
2. `news_bot.py` selects at most 2 stories: photo-first, never a
   repeat (posted ids plus title similarity >= 0.55), no farandula,
   politics, covers, rumor roundups or videos, sources rotated.
3. Each story is rewritten in Spanish in the Fabrizio Romano style by
   Gemini (`gemini-3.5-flash-lite`, free tier): 2-3 short paragraphs,
   each starting with one emoji only, no links, footer with the source
   name and `@kerter_oficial`.
4. The story is published with its photo to `@kerter_oficial` and
   marked posted in `telegram-news-state.json`, which is committed
   back to this repo so the state survives between Actions runs.

## Secrets (repo Settings -> Secrets and variables -> Actions)

- `GEMINI_API_KEY`: Gemini API key from Google AI Studio
  (https://aistudio.google.com/apikey), free tier, no card.
- `TELEGRAM_BOT_TOKEN`: token of `@kerter_partidos_bot` from BotFather.

Never put either value in a file, in chat or in a commit.

## Dry run

The workflow reads the repository variable `NEWS_BOT_DRY_RUN`.

- Unset or `true`: the bot fetches, selects and rewrites, prints the
  exact text it would have published, and publishes nothing. The
  state file is not changed or committed.
- Set it to `false` in Settings -> Secrets and variables -> Actions
  -> Variables: the bot publishes for real and commits the updated
  state file.

## Run it locally

```bash
cd news-bot
pip install -r requirements.txt
python3 kerter_telegram_news.py --candidates --limit 5 --max-age-hours 12
DRY_RUN=true GEMINI_API_KEY=... python3 news_bot.py
```

Live run (publishes to the channel):

```bash
DRY_RUN=false GEMINI_API_KEY=... TELEGRAM_BOT_TOKEN=... python3 news_bot.py
```

## Files

- `kerter_telegram_news.py`: news fetcher (candidates, photos, state).
- `news_bot.py`: selection, Gemini rewrite, Telegram publish.
- `telegram-news-state.json`: posted ids and titles. Seed from the
  Muse bot state, committed so every run starts from the same list.
- `requirements.txt`: Python dependencies for the Actions runner.
