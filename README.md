# TUSIM Postmaker

A Telegram bot that turns an event poster and a ticket link into a draft an editor can verify. Python extracts the facts, an LLM writes a short description, and the editor chooses the final version in a private chat.

**AI Engineering** · **Python Backend** · Python 3.12 · aiogram 3 · asyncio · Pydantic 2 · SQLite

![A fictional Blue Noise concert goes from a poster and a QTickets link through fact checking to a formatted Telegram draft.](docs/workflow.svg)

*Illustrated workflow in English. The bot serves Russian-speaking editors and generates Russian copy. It never publishes or schedules posts.*

[Offline demo](#offline-demo) · [AI engineering](#ai-engineering) · [Backend](#backend) · [Development history](docs/history.md) · [Operator guide](docs/guide.md)

## Offline demo

Start in the repository root with an activated Python 3.12 virtual environment.

```sh
python -m pip install -r requirements.txt
python -m demo
```

The [demo](demo.py) reads a fictional QTickets listing, converts **16:30 UTC to 19:30 in Rostov-on-Don**, and prints the confirmation card, draft and Telegram entities. The [companion test](tests/test_demo.py) supplies an editor correction of 20:15 and checks that it survives the entire pipeline.

The demo runs the real parser, fact reconciliation, SQLite storage, response validation and caption builder. It simulates confirmation and uses a fixed model response. After installation it needs no network, credentials or Telegram account.

## AI engineering

The model has a narrow job. It can change the prose while the ticket URL, schedule and rich footer stay under application control.

| Decision | Implementation |
| --- | --- |
| Which facts belong together? | [Provider adapters](app/services/source_events.py) reconcile duplicate listings by date, local time and venue. The [merge logic](app/services/event_enrichment.py) gives editor corrections priority and flags conflicting times for confirmation. |
| What can a model return? | Two adapters implement [AgentClient](app/agent/client.py). A [Pydantic schema](app/agent/schemas.py) requires all five response fields and rejects extra ones. Descriptions must contain 20–50 words, with no URLs or promo codes. |
| How does a bad response recover? | Both adapters reject repeated event dates and times. The [API adapter](app/agent/aikeys_client.py) retries once with a specific correction, including the measured word count for a length error. |
| What stays fixed when copy changes? | [PostBuilder](app/services/post_builder.py) applies the exact ticket URL to the heading and ticket link. It moves footer entities using [UTF-16 offsets](app/services/entities.py), preserving links and custom emoji. |

Supported sources include QTickets, Yandex Afisha, Afisha.ru and single-event Ticketscloud widgets. A failed lookup falls back to questions for the editor.

## Backend

**What happens if Telegram rejects a draft after generation?** The bot saves the prepared caption and its entities to SQLite before delivery. The editor can retry from that snapshot without another model request.

A [regression test](tests/test_draft_handlers.py) interrupts delivery, reopens SQLite, makes the original template unavailable and simulates two simultaneous retry clicks. It checks that the same caption and entities reach Telegram and that the model ran only once.

- **Concurrency.** Each poster has independent dialogue state. Draft locks coordinate edits and verification. A process-local queue serializes generation.
- **Recovery.** [SQLite](app/db/database.py) tracks prepared previews and verification progress. Unfinished conversations and waiting jobs can require resubmission after a restart.
- **Access.** The owner assigns editors to cities and grants moderation rights separately. Verification cleans up only the messages recorded for that draft.

### Optional discussion moderation

One configured supergroup can use local TG-Spam, owner feedback and an optional Linux RuBERT worker. A separate opt-in model review has a persistent daily quota. [The ban journal](app/db/ban_journal.py) separates confirmed bans from message deletion receipts.

Moderation is off by default. Enabling it allows real sanctions. Read the [group-specific deletion rule](docs/guide.md#discussion-moderation) before connecting a group.

## Run your own bot

1. Install the dependencies as shown above. Copy [`.env.example`](.env.example) to `.env` in a new installation. Keep existing settings when upgrading.
2. Set `TELEGRAM_BOT_TOKEN` and the owner's numeric `ALLOWED_TELEGRAM_USER_ID`. Leave `ANTISPAM_CHAT_ID` unset for editorial work.
3. Set `AIKEYS_API_KEY` for the default API Keys For You provider, or select `AGENT_PROVIDER=codex` with a configured Codex CLI. The selected provider receives the poster and editorial prompt. Requests can incur charges.
4. Run `python -m app.main` in the active environment or use `start.bat` on Windows. Run only one poller per token.
5. In private chat, send `/setup_template` and forward a regular post without a promo line. Send one poster with its ticket link to start a draft.

[Editor and moderator commands](docs/guide.md) · [Windows setup](PRODUCTION.md) · [Ubuntu and systemd](deploy/README.md) · [Architecture](memory/ARCHITECTURE.md)

## Tests and history

```sh
python -m pip check
python -m pytest -q -rs -p no:cacheprovider
```

[GitHub Actions](.github/workflows/tests.yml) is configured for Windows and Ubuntu. The default suite uses simulated Telegram and model calls. [Process integration tests](memory/TESTING.md) require the pinned TG-Spam files.

The [development timeline](docs/history.md) follows 13 merges from the original private project. The imported Git history preserves their order, dates and code changes. The original pull request conversations remain private.
