from aiogram.fsm.state import State, StatesGroup


REPLACEMENT_POSTER_PROMPT = "Пришли фото той же афиши без подписи и выбери «Заменить». Подпись уже сохранена."


class EventStates(StatesGroup):
    waiting_poster_confirmation = State()
    waiting_source_choice = State()
    waiting_source_confirmation = State()
    waiting_source_city = State()
    waiting_source_artist = State()
    cancelling = State()
    waiting_url = State()
    waiting_artist = State()
    waiting_date = State()
    waiting_time = State()
    waiting_reschedule = State()
    waiting_promo = State()
    waiting_venue_name = State()
    waiting_venue_address = State()
    waiting_venue_save = State()
    waiting_full_edit = State()
    waiting_draft_photo = State()
    waiting_template = State()
