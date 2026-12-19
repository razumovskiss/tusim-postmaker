"""Extra evidence for discussion spam. One guard belongs to one bot and group."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass

import aiosqlite

from app.db.spam_samples import SampleStore, normalize
from app.services import spam_signals as signals
from app.services.spam_review import SpamReview

SOCKET = "/run/tusim-rubert/score.sock"
WINDOW = 600
MAX_RECENT = 4096
PITCH = re.compile(
    r"\b(?:подработ\w+|ваканси\w*|зарабат\w*|заработ\w*|выплат\w*|удаленк\w*|"
    r"удаленная работа|пассивный доход|без вложений|набираем (?:людей|команду)|"
    r"бонус за регистрацию|быстрый доход|легкие деньги|раскрутка счета)\b"
)
REDIRECT = re.compile(r"\b(?:пиши(?:те)?|писать|стучать|подробности|условия|ссылка)\b.{0,30}\b(?:личн\w*|лс|профил\w*|био)\b")
PROTECTED = re.compile(r"\b(?:мерч\w*|спам\w*|скам\w*|обман\w*|предупреждени\w*|цитир\w*)\b")
INCOME = re.compile(
    r"\b(?:получа(?:й|ть|йте)|получить|доход\w*|зарабат\w*|заработ\w*)\b.{0,50}?\d[\d .,]{0,12}"
    r"(?:[ктk]\.?\s*(?:р\.?)?|тыс\w*\.?|руб\w*\.?|₽|р\.?)?\s*(?:руб\w*\.?\s*)?"
    r"(?:в|за)\s+(?:день|месяц|неделю|час|смену)\b"
)
ACTION = re.compile(
    r"\b(?:(?:на)?пиш(?:и|ите)|писать|обращайтесь|стучись|свяжись|жми|переходи(?:те)?|"
    r"подписывай(?:ся|тесь)|регистрируй(?:ся|тесь)|подробности|заказывай(?:те)?)\b"
)
PROMOTION = re.compile(
    r"\b(?:казино|букмекер\w*|промокод\w*|ставки на спорт|бесплатн\w* бонус\w*|"
    r"инвестиц\w*|крипт\w*|оптов\w*|прайс\w*|скидк\w*|наркотик\w*|мефедрон\w*|гашиш\w*)\b"
)
LINK = re.compile(r"(?:https?://|www\.|t\.me/|@\w{4,})", re.ASCII)
TRAVEL_EXPENSE = re.compile(
    r"\b(?:оплат\w*|перевод|скидываемся)\s+(?:за |на )?(?:такси|проезд|бензин)\b"
)


def protected(text: str) -> bool:
    return any(pattern.search(text) for pattern in (
        signals.REPORT_PREFIX, signals.REPORT_OR_DISCUSSION, signals.TICKET,
        signals.EVENT_CONTEXT, signals.CHATTER, signals.WORK_COMMUTE,
        signals.ASKING_ABOUT_AD, PROTECTED, TRAVEL_EXPENSE,
    ))


def independent_signs(text: str, *, enhanced: bool) -> bool:
    # Called only after the owner's ham and explicit offer_decision vetoes.
    contact = (signals.TELEGRAM_CONTACT.search(text) or signals.CONTACT.search(text)
               or REDIRECT.search(text) or signals.SHIFT_CONTACT.search(text))
    pay = signals.PAYOUT.search(text) or signals.SHIFT_PAY.search(text) or INCOME.search(text)
    pitch = PITCH.search(text) or signals.ADULT_OFFER.search(text) or signals.ILLICIT_JOB.search(text)
    if "подработ" in text and not signals.TELEGRAM_CONTACT.search(text):
        # A shift time can look like pay. A vague reference to a shift
        # without an actual wage and contact needs separate review.
        if not (contact and (signals.SHIFT_PAY.search(text) or INCOME.search(text))):
            return False
    if contact and (pay or (pitch and (enhanced or signals.HIRING.search(text) or ACTION.search(text)))):
        return True
    if ACTION.search(text) and (contact or LINK.search(text)) and PROMOTION.search(text):
        return True
    return bool(enhanced and pitch and pay and (signals.VAGUE_WORK.search(text) or signals.HIRING.search(text)))


async def local_score(text: str) -> float | None:
    if sys.platform != "linux":
        return None
    try:
        async with asyncio.timeout(1):
            reader, writer = await asyncio.open_unix_connection(SOCKET, limit=64)
            try:
                writer.write(json.dumps(text, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
                value = json.loads(await reader.readuntil(b"\n"))
                if type(value) in (float, int) and 0 <= value <= 1:
                    return float(value)
            finally:
                writer.close()
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError):
        pass
    return None


@dataclass
class GuardStats:
    early: int = 0
    repeats: int = 0
    crossposts: int = 0
    repeated_offers: int = 0
    scored: int = 0
    unavailable: int = 0
    matches: int = 0

    def summary(self) -> str:
        return (
            f"\nПроверок первых пяти сообщений: {self.early}"
            f"\nПовторов у разных авторов: {self.repeats}"
            f"\nПовторов автора под разными постами: {self.crossposts}"
            f"\nПовторных объявлений о найме: {self.repeated_offers}"
            f"\nRuBERT проверил: {self.scored}, сработал: {self.matches}"
            f"\nБез ответа RuBERT: {self.unavailable}"
        )


@dataclass
class Comment:
    seen: float
    author: int
    message: int
    thread: int | None
    digest: bytes
    removed: bool = False
    ban_id: int | None = None


class RecentComments:
    """Short-lived index for one discussion. No message bodies or quoted posts."""

    def __init__(self):
        self.posts: OrderedDict[int, Comment] = OrderedDict()

    def remember(self, text: str, author: int, message: int, thread: int | None) -> Comment:
        now = time.monotonic()
        while self.posts and next(iter(self.posts.values())).seen <= now - WINDOW:
            self.posts.popitem(last=False)
        digest = hashlib.sha256(normalize(text).encode()).digest()
        prior = self.posts.get(message)
        if prior and prior.author == author and prior.digest == digest and prior.thread == thread:
            return prior
        item = Comment(now, author, message, thread, digest)
        self.posts[message] = item
        self.posts.move_to_end(message)
        if len(self.posts) > MAX_RECENT:
            self.posts.popitem(last=False)
        return item

    def copies(self, item: Comment) -> list[Comment]:
        return [post for post in self.posts.values()
                if post.author == item.author and post.digest == item.digest]

    def cross_posted(self, item: Comment) -> bool:
        return bool(item.thread and any(
            post.thread and post.thread != item.thread and post.message != item.message
            for post in self.copies(item)
        ))


class DiscussionGuard:
    def __init__(self, store: SampleStore):
        self.store = store
        self.stats = GuardStats()
        self.recent: OrderedDict[bytes, tuple[float, int]] = OrderedDict()
        self.capacity = asyncio.Semaphore(8)
        self.review: SpamReview | None = None

    async def early(self, author: int, message: int) -> bool:
        db = self.store.database.connection
        key = (self.store.bot_id, self.store.chat_id, author)
        try:
            # One atomic capped insert. Re-delivery or an edit consumes no slot.
            await db.execute(
                """INSERT OR IGNORE INTO first_messages(bot_id,chat_id,user_id,message_id)
                   SELECT ?,?,?,? WHERE (SELECT COUNT(*) FROM first_messages
                   WHERE bot_id=? AND chat_id=? AND user_id=?) < 5""", (*key, message, *key),
            )
            await db.commit()
            async with db.execute(
                """SELECT 1 FROM first_messages
                   WHERE bot_id=? AND chat_id=? AND user_id=? AND message_id=?""", (*key, message),
            ) as cursor:
                return await cursor.fetchone() is not None
        except aiosqlite.Error:
            return False

    def repeated(self, text: str, author: int) -> bool:
        now = time.monotonic()
        while self.recent and next(iter(self.recent.values()))[0] <= now - WINDOW:
            self.recent.popitem(last=False)
        if len(text) < 30:
            return False
        key = hashlib.sha256(text.encode()).digest()
        previous = self.recent.pop(key, None)
        self.recent[key] = (now, author)
        if len(self.recent) > MAX_RECENT:
            self.recent.popitem(last=False)
        return previous is not None and previous[1] != author

    async def classify(self, text: str, normalized: str, enhanced: bool, *, crosspost: bool = False) -> bool:
        clean = normalized.replace("ё", "е").replace("\\", "")
        if protected(clean):
            return False
        staffing = signals.paid_staffing(clean)
        # A repeated paid recruitment pitch in distinct discussions is a
        # group rule. No need to wait for another paid review of the copy.
        if crosspost and staffing:
            self.stats.repeated_offers += 1
            return True
        enhanced = enhanced or crosspost
        signs = staffing or independent_signs(clean, enhanced=enhanced)
        if not signs and not self.review:
            return False
        if self.capacity.locked():
            self.stats.unavailable += 1
            return False
        async with self.capacity:
            score = await local_score(text)
        if score is None:
            self.stats.unavailable += 1
        else:
            self.stats.scored += 1
            if signs and score >= (0.99 if enhanced else 0.995):
                self.stats.matches += 1
                return True
        if not self.review:
            return False
        # A separate route for novel wording. No keyword list or punctuation
        # gate can prevent a high neural score from reaching the reviewer.
        redirect = LINK.search(clean) or signals.CONTACT.search(clean) or REDIRECT.search(clean)
        lure = PITCH.search(clean) or PROMOTION.search(clean) or signals.ILLICIT_JOB.search(clean)
        if signs or (score is not None and score >= 0.90) or (redirect and (ACTION.search(clean) or lure)):
            confirmed = await self.review.check(text)
            # A broad neural suspicion can request review. Sanctions also
            # require corroboration from the message or a strong local score.
            return bool(confirmed and (signs or (redirect and (ACTION.search(clean) or lure))
                                       or (score is not None and score >= 0.99)))
        return False
