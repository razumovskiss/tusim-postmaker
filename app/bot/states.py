from aiogram.fsm.state import State, StatesGroup


class EventStates(StatesGroup):
    waiting_source_choice = State()
    waiting_source_confirmation = State()
    waiting_source_city = State()
    waiting_source_artist = State()
    cancelling = State()
    waiting_url = State()
    waiting_artist = State()
    waiting_date = State()
    waiting_venue_name = State()
    waiting_venue_address = State()
    waiting_venue_save = State()
    waiting_full_edit = State()
    waiting_template = State()
