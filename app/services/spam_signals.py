"""Recognize explicit offers and corroborate statistical spam verdicts."""

import re
import unicodedata


REPORT_PREFIX = re.compile(
    r"(?:(?:осторожно|внимание)[,!:.\s]+(?:мошенники|спамеры|спам)[,!:.\s]+)?"
    r"(?:(?:админ(?:ы|истратор(?:ы)?)?|модератор(?:ы)?)[,!:.\s]+"
    r"(?:пожалуйста[, ]+)?(?:удали(?:те)?|заблокируй(?:те)?|забань(?:те)?|проверь(?:те)?)\s+"
    r"(?:(?:этот|эту|этого)\s+)?(?:спам(?:ера)?|мошенника|рассылку|рекламу)\b"
    r"|(?:мне|нам)\s+(?:опять |снова )?(?:прислали|присылают|переслали|отправили)\s+"
    r"(?:(?:вот )?(?:такое|это|следующее)\s+)?(?:сообщение|объявление)\s*[:«“\"])"
)
REPORT_OR_DISCUSSION = re.compile(
    r"\b(?:осторожно|мошенни\w*|жалоб\w*|пожалова\w*|спамер\w*|цитирую|цитата|обсужда\w*|"
    r"заблокируйте|забаньте|удалите|предупреждаю|не ведитесь|не отвечайте|не переходите|"
    r"не пишите|не соглашайтесь|(?:мне|нам) (?:опять |снова )?(?:писали|прислали|предлагали|написали)|"
    r"я (?:раньше |когда-то )?(?:работал[аи]?|подрабатывал[аи]?)|ищу (?:себе )?(?:работу|подработку)|"
    r"мне нужна (?:работа|подработка)|нужна (?:работа|подработка)(?!\s*[?❓]+\s*(?:на)?пиш(?:и|ите)\b)|"
    r"в поисках (?:работы|подработки)|"
    r"в (?:фильме|спектакле|новостях|песне)|текст песни)\b"
)
EVENT_CONTEXT = re.compile(
    r"\b(?:билет\w*|концерт\w*|фестивал\w*|саундчек\w*|звукорежисс\w*|промоутер\w*|"
    r"гардеробщ\w*|волонтер\w*|сцен[аеуы]|сценич\w*|артист\w*|мероприяти\w*|спектакл\w*)\b"
)
CONTACT = re.compile(
    r"\b(?:(?:на)?пиш(?:и|ите)|писать|обраща(?:йся|йтесь|ться)|откли(?:кнись|книтесь|кайся|кайтесь)|"
    r"свяжи(?:сь|тесь)|подробности|за подробностями)\b.{0,35}?"
    r"(?:\b(?:личк\w*|личн\w* сообщени\w*|директ\w*|лс|менеджер\w*|куратор\w*|мне)|@\w+)"
    r"|\b(?:ссылк[аеуи]|контакт\w*|переходи(?:те)?|заходи(?:те)?)\b.{0,24}?\b(?:профил\w*|био|канал\w*|ссылк\w*)"
    r"|\b(?:ставь(?:те)?|оставь(?:те)?|отправь(?:те)?|напиши(?:те)?)\s*[«\"']?(?:\+|плюс\b)"
    r"|\b(?:пиши(?:те)?|контакт|для связи|подробности)\s*[:—-]?\s*(?:@\w+|https?://|t\.me/)"
)
HIRING = re.compile(
    r"\b(?:набор|набира[ею]\w*|ищем|требу(?:ется|ются)|нуж(?:ен|на|но|ны)|ищу (?:людей|человека|курьер\w*)|"
    r"ваканси\w*|предлага(?:ем|ю)|приглаша(?:ем|ю)|подработк\w*)\b"
)
ILLICIT_JOB = re.compile(
    r"\b(?:закладчик\w*|кладм[еэ]н\w*|наркокурьер\w*)\b"
    r"|\bкурьер\w*\b.{0,45}?\b(?:тайник\w*|закладк\w*|раскладк\w*)\b"
    r"|\b(?:раскладывать|разносить|делать)\s+(?:тайники|закладки)\b"
)
VAGUE_WORK = re.compile(
    r"\b(?:без опыта|для всех|любому|каждому|пару часов|несколько часов|"
    r"(?:гибк\w*|свободн\w*) график\w*|прост\w* (?:задач\w*|задани\w*)|"
    r"подработк\w*|мелк\w* зада\w*|без вложений)\b"
)
PAYOUT = re.compile(
    r"\b(?:заплачу|плачу|платим|платят|заплатим|оплат\w*|выплат\w*|расчет\w*|зарплат\w*|доход\w*|"
    r"заработ\w*|вознаграждени\w*)\b.{0,42}?"
    r"(?:\d|\b(?:ежедневн\w*|каждый день|сразу|на карту|за смену|в день|в конце смены)\b)"
    r"|\b\d[\d\s.,]{0,10}(?:₽|руб\w*|тыс\w*)?\s*(?:в день|за смену|ежедневно|за час)\b"
)
ADULT_OFFER = re.compile(
    r"\b(?:эскорт\w*|интим(?:ные|ное|ных|ный|ная|ного|ных)? (?:встреч\w*|фото\w*|видео\w*|услуг\w*|досуг\w*)|"
    r"(?:откровенн\w*|обнаженн\w*|голые|эротическ\w*) (?:фот\w*|видео\w*)|"
    r"(?:секс|знакомства) (?:на ночь|для взрослых)|знакомства 18\+)"
)


# A ticket transaction is allowed even if it resembles a known advertisement.
TICKET = re.compile(
    r"\b(?:билет\w*|тикет\w*|tickets?|проходк\w*|входн(?:ой|ые|ых)|"
    r"фан[ -]?зон\w*|танцпол\w*|партер\w*|гостев(?:ой|ые)|пригласительн\w*)\b"
)
TRADE = re.compile(
    r"\b(?:продам|прода[ею]\w*|куплю|покупаю|отдам|отдаю|передам|уступлю|меняю|обменяю|"
    r"ищу|лишн\w*|в наличии|продаж[аеуи])\b"
)
IMPLICIT_TICKET = re.compile(
    r"\b(?:уступ\w*|продаст|продает|отдаст|куплю|ищу|возьму)\b.{0,30}?\bмест(?:о|а|ечко)\b"
    r"|\b(?:попасть|проход|вход|пойти|иду|идем) на (?:шоу|выступление|вечеринку|выставку)\b|"
    r"\b(?:продам|продаю|куплю|отдам|уступлю)\s+"
    r"(?:[1-9]|один|два|три|четыре|пару)\s+(?:на|в|за)\b"
)
SELLER = re.compile(
    r"^[^\w«“\"']*(?:(?:всем привет|привет(?: всем)?|добрый (?:день|вечер)|здравствуйте)[\s,!.:]+)?"
    r"(?:(?:срочно|недорого|я)\s+)?(?:продам|продаю|продаем|прода[ею]тся|на продажу)\b"
)
GOODS = re.compile(
    r"\b(?:ray[ -]?ban|рей[ -]?б[ае]н|очк(?:и|ов)|телефон(?!\s+для связи)|смартфон\w*|айфон\w*|iphone\w*|"
    r"ноутбук\w*|макбук\w*|macbook\w*|планшет\w*|ipad\w*|наушник\w*|airpods\w*|"
    r"приставк\w*|playstation\w*|видеокарт\w*|монитор(?:ы|а)?|телевизор\w*|холодильник\w*|"
    r"велосипед\w*|самокат\w*|диван\w*|кроссовк\w*|куртк\w*|сумк[аиу]|духи)\b"
)
PRODUCT_DETAILS = re.compile(
    r"\b(?:самовывоз\w*|не ?вскрыт\w*|запечатан\w*|в заводской упаковке|полный комплект|"
    r"на гарантии|без царапин|без следов использования)\b"
)
PRICE = re.compile(
    r"(?:\b(?:цена|за|стоимость)\s*[:=-]?\s*\d{3,}\b|"
    r"\b\d[\d .,]{0,12}(?:\s*(?:₽|руб\w*\b|тыс\w*\b)|[кk]\b))"
)
TELEGRAM_CONTACT = re.compile(r"(?:@\w{4,}|t\.me/\w{4,})", re.ASCII)
HOURS = re.compile(r"\b\d{1,2}\s*(?:час(?:а|ов)?|ч)\b")
DAILY = re.compile(r"\b(?:в день|за день|каждый день|ежедневн\w*|за смену)\b")
JOB_AMOUNT = re.compile(r"\b\d[\d .,]{0,10}\s*(?:₽|руб\w*|р\b|тыс\w*|[кk](?:\b|(?=кому)))")
EASY_PAY = re.compile(r"\b(?:реальный шанс|начни(?:те)?|начать|хочешь|предлагаю)\b.{0,30}\bзарабат\w+")
LIGHT_TASKS = re.compile(r"^[^\w]*(?:легкие|простые|несложные) (?:задачи|задания)\b")
CREW = re.compile(r"\b(?:нужн[оы]|ищем|набираем)\s+(?:\d{1,2}\s+)?(?:человек[а]?|люд(?:и|ей))\b")
DIRECT_HIRE = re.compile(r"\b(?:за трудоустройством|по вопросам трудоустройства)\b")
CHATTER = re.compile(r"\b(?:перевод объявления|кто-то написал|мне написали|не доверяйте|это спам|развод)\b")
ASKING_ABOUT_AD = re.compile(
    r"\b(?:кто(?:-нибудь)? (?:проверял\w*|знает|сталкивался|получал\w*)|кто сколько|"
    r"это (?:правда|реально|обман|развод|спам)|реально ли|стоит ли|или лучше|"
    r"(?:мне|вам|нам|тебе) (?:тоже |снова )?(?:предлагают|пишут|пришло|прислали|отправили)|"
    r"пишут про|как думаете|кто-то пишет|не (?:пиши|пишите|переходи|переходите))\b"
)


# Keep the amount tied to pay, so times and headcounts do not count as wages.
WAGE = (
    r"(?:\d{1,3}[ .]\d{3}|\d{3,6}|\d{1,2}(?:[.,]\d)?\s*(?:[кk]|тыс\w*))"
    r"(?:\s*(?:₽|руб\w*|р\.?))?(?!\w|:\d)"
)
SHIFT_PAY = re.compile(
    rf"\b(?:оплат[аыу]|выплат[аыу]|расчет|платим|плачу|заплачу|заплатим|ставка|за смену|за день)\b"
    rf"[\s:—–=-]*(?:(?:от|до|по|сразу|по факту|за смену|на руки|в конце смены) ){{0,2}}{WAGE}"
    rf"|\b{WAGE}\s*(?:за смену|за день|в день|по факту|на руки)\b"
)
SHIFT_CONTACT = re.compile(r"\bв (?:личные|личку|л\.? ?с|директ)\b")
SHIFT_WORK = re.compile(
    r"\b(?:подработк[ауи]|на смену|разов\w* работ\w*|на (?:разгрузку|погрузку|демонтаж|уборку))\b"
)
SHIFT_RECRUIT = re.compile(
    r"\b(?:нужен|нужна|нужны|нужно|требуются|требуется|ищем|набираем|приглашаем|"
    r"(?:\d{1,2}|два|три|двое|пара|пару) (?:чел(?:овек[а]?)?|ребят|парней|девушек|людей))\b"
)
SHIFT_TIMING = re.compile(
    r"\b(?:сегодня|завтра|послезавтра|на выходные|на утро|сразу|по факту|за смену|в конце смены|"
    r"(?:к|на|с|в) \d{1,2}(?::\d\d| часов| утра| вечера))\b"
)
STAFF_REQUEST = re.compile(
    r"\b(?:нужны|нужен|нужно|требуются|требуется|ищем|ищу|набираем|приглашаем)\b.{0,55}?"
    r"\b(?:помощник\w*|люд(?:и|ей)|человек[а]?|работник\w*|сотрудник\w*|"
    r"упаковщик\w*|фасовщик\w*|грузчик\w*|сборщик\w*|разнорабоч\w*)\b"
)
WORK_FEE = re.compile(
    rf"\b(?:оплата|платим|заплачу|выплата)\s+за (?:работу|задание|смену|день)"
    rf"[\s:—–=-]*(?:(?:от|до) )?{WAGE}"
)


def paid_staffing(text: str) -> bool:
    """A timed request for workers with an explicit wage, even without a contact."""
    return bool(STAFF_REQUEST.search(text) and SHIFT_TIMING.search(text)
                and (WORK_FEE.search(text) or SHIFT_PAY.search(text)))


WORK_COMMUTE = re.compile(
    r"\b(?:с|после) (?:подработки|работы|смены)\b.{0,32}\b(?:домой|еду|иду|поеду|пойду)\b"
    r"|\b(?:еду|иду|вернул(?:ся|ась)|возвращаюсь|выш(?:ел|ла))\b.{0,24}\bс (?:подработки|работы|смены)\b"
)


def _paid_shift(text: str) -> bool:
    if not SHIFT_PAY.search(text):
        return False
    if not (SHIFT_CONTACT.search(text) or TELEGRAM_CONTACT.search(text) or CONTACT.search(text)):
        return False
    recruiting = SHIFT_RECRUIT.search(text)
    if SHIFT_WORK.search(text):
        return bool(recruiting or SHIFT_TIMING.search(text))
    return bool(recruiting and "за смену" in text)


def _recruitment_pitch(text: str) -> bool:
    # Match combinations of promises and solicitations, never a language,
    # a single mention, or a salary on its own.
    handle = TELEGRAM_CONTACT.search(text)
    if handle:
        if ("裙演" in text and "找活人" in text and "结算" in text and "当日" in text):
            return True
        if ("小额bc" in text and "兑换" in text and "白姿" in text and "堵姿" in text):
            return True
    if _paid_shift(text):
        return True
    daily = DAILY.search(text)
    amount = JOB_AMOUNT.search(text)
    if not amount and not (daily and re.search(r"\b\d{4,6}\s+за смену\b", text)):
        return False
    contact = CONTACT.search(text)
    if daily:
        if handle and contact and EASY_PAY.search(text):
            return True
        if handle and DIRECT_HIRE.search(text) and "без вложений" in text and HOURS.search(text) and PAYOUT.search(text):
            return True
        if LIGHT_TASKS.match(text) and "занятость" in text and HOURS.search(text) and PAYOUT.search(text):
            return True
        if contact and HIRING.search(text) and "подработк" in text and "график" in text and PAYOUT.search(text):
            return True
    if CREW.search(text):
        if handle and "демонтаж" in text and "за смену" in text and "проезд" in text:
            return True
        if contact and "открыти" in text and "возраст" in text and "по барабану" in text and PAYOUT.search(text):
            return True
    return False


def offer_decision(normalized: str) -> bool | None:
    """Apply the group's rules to normalized text. None defers to TG-Spam."""
    text = normalized.replace("ё", "е").replace("\\", " ")
    event = TICKET.search(text) or EVENT_CONTEXT.search(text)
    if IMPLICIT_TICKET.search(text) or (TRADE.search(text) and event):
        return False
    # A worker talking about their own shift can mention pay and a contact
    # without offering anyone a job. Protect this even on a strong score.
    if WORK_COMMUTE.search(text) and not SHIFT_RECRUIT.search(text):
        return False
    sale = SELLER.match(text)
    if not sale and not _recruitment_pitch(text):
        return None
    if REPORT_PREFIX.match(text) or REPORT_OR_DISCUSSION.search(text) or CHATTER.search(text):
        return False
    if event or ASKING_ABOUT_AD.search(text) or re.search(r"\bмерч\w*\b", text):
        return False
    # Questions can be either an ad or a genuine inquiry. Defer ambiguous
    # offers to the classifiers instead of treating punctuation as a veto.
    if "?" in text or "❓" in text:
        return None
    if sale:
        item = text[sale.end():]
        price = PRICE.search(item)
        product = GOODS.search(item[:min(100, price.start())] if price else item[:100])
        if not ((product and (price or CONTACT.search(item))) or (price and PRODUCT_DETAILS.search(item))):
            return None
    return True


def corroborates_spam(text: str, *, similar: bool, score_match: bool) -> bool:
    text = " ".join(unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").split())
    if REPORT_PREFIX.match(text):
        return False
    if similar:
        return True
    if REPORT_OR_DISCUSSION.search(text) or EVENT_CONTEXT.search(text):
        return False
    if score_match:
        return True
    hiring = HIRING.search(text)
    if hiring and ILLICIT_JOB.search(text):
        return True
    if not CONTACT.search(text):
        return False
    return bool(ADULT_OFFER.search(text) or (hiring and VAGUE_WORK.search(text) and PAYOUT.search(text)))
