from __future__ import annotations

from dataclasses import dataclass, field

from app.agent.client import AgentClient
from app.config import Settings
from app.db.database import Database
from app.services.active_operations import ActiveOperations
from app.services.event_parser import EventParser
from app.services.event_enrichment import EventEnrichmentService
from app.services.generation_queue import GenerationQueue
from app.services.image_service import ImageService
from app.services.post_builder import PostBuilder
from app.services.source_events import SourceEventClient
from app.services.template_service import TemplateService
from app.services.venue_service import VenueService


@dataclass(frozen=True)
class AppServices:
    settings: Settings
    database: Database
    venues: VenueService
    parser: EventParser
    sources: SourceEventClient
    enrichment: EventEnrichmentService
    templates: TemplateService
    builder: PostBuilder
    images: ImageService
    queue: GenerationQueue
    agent: AgentClient
    operations: ActiveOperations = field(default_factory=ActiveOperations)
