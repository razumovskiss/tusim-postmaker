"""Offline tour of the real parser, fact merge and caption builder. Run python -m demo."""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from app.agent.prompts import description_repeats_schedule
from app.agent.schemas import AgentResult
from app.db.database import Database
from app.models import PendingEvent, RichFragment, StoredEntity, TemplateData
from app.services.entities import utf16_length
from app.services.event_enrichment import EventEnrichmentService, source_confirmation_text
from app.services.post_builder import BuiltPost, PostBuilder
from app.services.source_events import parse_event_page
from app.services.venue_service import VenueService

# The URL identifies the parser. The synthetic page is never fetched.
URL = "https://qtickets.ru/event/demo-tusim?ref=editor"
PAGE = """
<script type="application/ld+json">
{
  "@type": "MusicEvent",
  "name": "Travis Scott",
  "startDate": "2030-10-18T16:30:00Z",
  "location": {
    "name": "Зал «Орбита»",
    "timeZone": "Europe/Moscow",
    "address": {"addressLocality": "Ростов-на-Дону", "streetAddress": "ул. Примерная, 8"}
  },
  "description": "Вымышленный пример для демонстрации редактора. Концерт не анонсирован."
}
</script>
"""
COPY = (
    "Представьте, что вы на концерте Travis Scott. Весь зал подхватывает первую строчку, бас чувствуешь даже на последних рядах. "
    "А теперь выберите трек, с которого всё начнётся!"
)


async def build_demo(editor_time: str | None = None) -> tuple[str, BuiltPost]:
    source, = parse_event_page(URL, PAGE)
    request = PendingEvent(
        telegram_user_id=1, telegram_message_id=1, photo_file_id="demo",
        local_image_path="demo.jpg", event_url=URL,
    )
    if editor_time:
        request.time = editor_time
        request.user_fields = ["time"]

    with TemporaryDirectory(prefix="tusim-demo-") as directory:
        db = Database(Path(directory) / "demo.db")
        await db.connect()
        try:
            await db.initialize()
            venues = VenueService(db, Path(__file__).parent / "config" / "venues.json")
            await venues.initialize()
            event = await EventEnrichmentService(venues).apply(request, source)
            card = source_confirmation_text(event)

            # The editor's confirmation and the model response are simulated.
            event.source_confirmed = True
            result = AgentResult(artist=None, description=COPY, age_restriction=None, extra_info=None, warnings=[])
            if description_repeats_schedule(result.description, event.date, event.time):
                raise ValueError("Demo copy repeats the schedule")
            draft = await db.create_draft(
                event, description=result.description, age_restriction=None, extra_info=None, warnings=[],
            )
        finally:
            await db.close()

    footer = RichFragment(text="🎸 ТУСИМ", entities=[
        StoredEntity(type="custom_emoji", offset=0, length=utf16_length("🎸"), custom_emoji_id="42"),
    ])
    template = TemplateData(captured_at=datetime.now(timezone.utc), footer=footer)
    return card, PostBuilder().build(draft, template)


async def main() -> None:
    card, post = await build_demo()
    print("TUSIM Postmaker | Fictional example. No concert is being announced.\n\n1 / Fact check (Russian editor view)\n")
    print(card)
    print("\n2 / Telegram draft with a fixed Russian description\n")
    print(post.text)
    print("\n3 / Ticket links and UTF-16 entity lengths\n")
    for entity in post.entities:
        if entity.type in {"text_link", "custom_emoji"}:
            print(entity.extract_from(post.text), "→", entity.url or "custom_emoji", f"({entity.length} UTF-16)")


if __name__ == "__main__":
    if not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main())
