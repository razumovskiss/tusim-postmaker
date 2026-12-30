<p align="center">
  <a href="https://t.me/tusimrostovnadony"><img src="docs/telegram.svg" alt="Telegram" width="128" height="36"></a>
</p>

# TUSIM Postmaker

We use this Telegram bot to draft concert announcements for TUSIM in Rostov-on-Don. An editor sends a poster and a ticket link, checks the event details and gets a Russian-language draft back in the same chat. The editor decides what to publish.

![A Travis Scott poster and ticket link become an editable fact card and a Telegram draft.](docs/workflow.svg)

## Try the example

With Python 3.12 and a virtual environment active, run these commands from the repository root.

```sh
python -m pip install -r requirements.txt
python -m demo
```

The [demo](demo.py) parses a Travis Scott listing from local HTML. It extracts the date, time and venue, saves a draft in a temporary SQLite database and prints the caption with its Telegram links.

The description is fixed so you can run this offline without API keys. The [test](tests/test_demo.py) also checks what happens when the editor changes the time to 20:15. Both the confirmation card and the finished draft must show the correction.

## What the model writes

The model writes 20–50 words of Russian copy. It receives the poster and confirmed event details. Python builds the heading, schedule, ticket links and footer.

- [Source adapters](app/services/source_events.py) read QTickets, Yandex Afisha, Afisha.ru and single-event Ticketscloud widgets. If two performances share a title, the bot checks the date, local time and venue before combining their details.
- [AgentClient](app/agent/client.py) supports an HTTP API and Codex CLI. Both adapters validate the [structured response](app/agent/schemas.py) and reject descriptions that repeat the schedule. The API adapter can retry once with a correction such as the actual word count.
- [PostBuilder](app/services/post_builder.py) uses the editor’s original ticket URL twice. When the description changes length, it recalculates [UTF-16 offsets](app/services/entities.py) so links and custom emoji stay attached to the right text.

## When Telegram fails mid-draft

Before sending a preview, the bot saves the caption and its formatting in [SQLite](app/db/database.py). If delivery fails, the editor can use `/retry_preview` to send that version again without paying for another generation.

One [regression test](tests/test_draft_handlers.py) interrupts delivery, reopens the database, makes the old template unavailable and simulates two simultaneous retry clicks. It checks that Telegram receives the saved caption and that the model ran only once.

The backend uses aiogram 3 and asyncio. Each poster has its own conversation state. Draft locks coordinate edits and verification. Generation runs one request at a time. Saved previews survive restarts, while unfinished conversations and queued jobs may need to be submitted again.

## Running the bot

1. Install the dependencies above. For a new installation, copy [`.env.example`](.env.example) to `.env`.
2. Set `TELEGRAM_BOT_TOKEN` and the owner’s numeric `ALLOWED_TELEGRAM_USER_ID`. Leave `ANTISPAM_CHAT_ID` unset for editorial work.
3. Set `AIKEYS_API_KEY` for API Keys For You, or select `AGENT_PROVIDER=codex` with a configured Codex CLI. Live requests send the poster and prompt to the selected provider and can incur charges.
4. Run `python -m app.main` or use `start.bat` on Windows. Run one polling process per token.
5. Send `/setup_template` in private chat and forward a regular post without a promo line. Then send one poster with its ticket link.

The owner assigns editors to cities and grants moderation access separately. Optional discussion moderation uses local TG-Spam, owner feedback and, on Linux, an optional RuBERT worker. External review has a daily quota. Read the [deletion and ban rules](docs/guide.md#discussion-moderation) before enabling it.

[Operator guide](docs/guide.md) · [Windows setup](PRODUCTION.md) · [Ubuntu service](deploy/README.md)

## Tests

```sh
python -m pip check
python -m pytest -q -rs -p no:cacheprovider
```

[GitHub Actions](.github/workflows/tests.yml) is configured for Windows and Ubuntu. Tests simulate Telegram and model calls. The [classifier integration tests](memory/TESTING.md) require the pinned TG-Spam files.

[Architecture](memory/ARCHITECTURE.md) · [Development history across 13 merges](docs/history.md)
