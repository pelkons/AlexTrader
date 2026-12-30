"""Site language. Russian is the source text; `t()` returns the English version when the language is `en`.

Text written by the analyst (theses, reports, playbook) stays in its original language; only the site's
own labels and system messages are translated. An unknown string is returned unchanged.
"""

from __future__ import annotations

import re
from contextvars import ContextVar

LANGS = {"ru": "RU", "en": "EN"}
COOKIE = "lang"
DEFAULT = "ru"

_lang: ContextVar[str] = ContextVar("lang", default=DEFAULT)


def set_lang(code: str | None) -> str:
    code = code if code in LANGS else DEFAULT
    _lang.set(code)
    return code


def current() -> str:
    return _lang.get()


EN = {
    "Аудит": "Audit",
    "Раз в неделю, после вечернего разбора последней сессии недели, отдельный независимый агент оценивает работу аналитика: отличает качество решений от везения, проверяет плейбук и даёт советы. Он ничего не торгует и не меняет лимиты. Его замечания читает аналитик, но принимает только то, что подтверждается фактами.":
        "Once a week, after the evening analysis of the week's last session, a separate independent agent assesses the analyst's work: it tells decision quality from luck, checks the playbook and gives advice. It trades nothing and changes no limits. The analyst reads its remarks but adopts only what the facts support.",
    "Неделя до": "Week ending", "Выборка:": "Sample:", "Полный отчёт": "Full report",
    "Аудитов пока нет — первый появится после вечернего разбора в последнюю торговую сессию недели.":
        "No audits yet — the first appears after the evening analysis of the week's last trading session.",
    "хорошо": "good", "нормально": "fine", "слабо": "weak", "мало данных": "not enough data",
    # navigation, header, footer
    "сухой прогон": "dry run",
    "Обзор": "Overview", "Разборы": "Analyses", "Сделки": "Trades", "Плейбук": "Playbook",
    "Лимиты": "Limits", "Брокер": "Broker", "Журнал": "Journal",
    "● Торговля идёт": "● Trading", "❚❚ Пауза": "❚❚ Pause", "■ Всё закрыто": "■ All closed",
    "Выйти": "Log out", "Счёт": "Account", "Счёт против SPY и QQQ": "Account vs SPY and QQQ",
    "Время —": "Time zone:",
    # login
    "Вход на сайт": "Login", "Вход для владельца счёта": "Account owner login",
    "Пароль": "Password", "Войти": "Log in",
    "Слишком много попыток, подождите 15 минут": "Too many attempts, wait 15 minutes",
    "Неверный пароль": "Wrong password",
    # overview
    "Капитал": "Equity", "с начала": "since start", "Сегодня": "Today", "к прошлому закрытию": "vs previous close",
    "Индексы за тот же период": "Indexes over the same period", "с первого дня счёта": "since the account's first day",
    "Деньги": "Cash", "свободно": "free", "в акциях · просадка от пика": "in stocks · drawdown from peak",
    "Сессия": "Session", "(сегодня)": "(today)",
    "Разбор аналитика:": "Analyst review:", "читать разбор →": "read the review →",
    "Счёт против индексов": "Account vs indexes", "все линии = 100 в первый день": "all lines = 100 on day one",
    "График появится после первого торгового дня.": "The chart appears after the first trading day.",
    "Позиции": "Positions", "Акция": "Stock", "Кол-во": "Qty", "Средняя": "Average", "Цена": "Price",
    "Результат": "P&L", "Доля": "Weight", "Стоп": "Stop", "Цель": "Target", "· трейлинг": "· trailing",
    "Нажмите на акцию — полная карточка с тезисом, ценами и стопом.": "Tap a stock for the full card with thesis, prices and stop.",
    "Позиций нет.": "No positions.", "Управление": "Controls",
    "Новых покупок не будет. Стопы и продажи продолжают работать.": "No new buys. Stops and sells keep working.",
    "▶ Возобновить торговлю": "▶ Resume trading", "Сейчас:": "Now:", "Брокер:": "Broker:",
    "Аварийная кнопка — закрыть все позиции": "Emergency button — close all positions",
    "Все позиции будут проданы по рынку (в торговые часы), неисполненные заявки отменены, торговля остановлена. Для подтверждения введите слово":
        "All positions will be sold at market (during trading hours), open orders cancelled and trading stopped. To confirm, type the word",
    "ЗАКРЫТЬ": "CLOSE", "Закрыть всё": "Close everything",
    "Для закрытия всех позиций введите слово ЗАКРЫТЬ": "To close all positions type the word CLOSE",
    # today status
    "исполнено": "executed", "пропущено": "skipped", "разбор готов": "analysis ready",
    "идёт разбор": "analysis running", "ждёт": "waiting",
    "разбор начнётся за 90 минут до открытия": "the analysis starts 90 minutes before the open",
    # broker
    "Сейчас": "Now", "Исполняет ордера:": "Executes orders:", "Вход в бумажный счёт IBKR": "IBKR paper account login",
    "Логин и пароль": "Login and password of the", "бумажного": "paper",
    "счёта (Paper Trading). Они сохраняются в файл на сервере, доступный только системе, и больше нигде не показываются — ни на сайте, ни Claude. По ним шлюз IB Gateway сам входит в счёт.":
        "account (Paper Trading). They are saved in a file on the server that only the system can read and are shown nowhere else — neither on the site nor to Claude. IB Gateway uses them to log in by itself.",
    "Логин:": "Login:", "· пароль:": "· password:", "(изменено": "(changed",
    "Логин бумажного счёта": "Paper account login", "Пароль бумажного счёта": "Paper account password",
    "(оставьте пустым, чтобы не менять)": "(leave empty to keep it)", "Сохранить": "Save",
    "не задан": "not set", "сохранён": "saved",
    "Сохранено на сервере": "Saved on the server",
    "симулятор": "simulator", "IBKR, бумажный счёт": "IBKR, paper account",
    "сверки ещё не было": "no reconciliation yet",
    "позиции и деньги совпадают со счётом": "positions and cash match the account",
    # journal
    "Журнал событий": "Event journal",
    "Всё, что происходило в системе, последние 300 событий. Записи не меняются и не удаляются.":
        "Everything that happened in the system, the last 300 events. Records are never changed or deleted.",
    "Время": "Time", "Событие": "Event", "Подробности": "Details",
    # limits
    "Лимиты риска": "Risk limits",
    "Аналитик видит эти лимиты, но изменить их не может. Риск-движок проверяет по ним каждое решение. Изменения действуют со следующего решения.":
        "The analyst sees these limits but cannot change them. The risk engine checks every decision against them. Changes apply from the next decision.",
    "Комментарий к изменению (попадёт в историю)": "Comment on the change (goes into the history)",
    "Сохранить лимиты": "Save limits", "Пополнение и вывод": "Deposits and withdrawals",
    "Свободные деньги:": "Free cash:", ". Сейчас это виртуальный счёт.": ". For now this is a virtual account.",
    "Сумма, $ (минус — вывод)": "Amount, $ (negative — withdrawal)", "Комментарий": "Comment", "Провести": "Post",
    "История лимитов": "Limits history", "начальные лимиты": "initial limits",
    "Изменений нет": "No changes", "Лимиты сохранены": "Limits saved", "Счёт обновлён": "Account updated",
    "Нельзя вывести больше свободных денег": "Cannot withdraw more than the free cash",
    "пользователь (сайт)": "user (site)", "пополнение с сайта": "deposit from the site", "вывод с сайта": "withdrawal from the site",
    "высокая": "high", "средняя": "medium", "низкая": "low",
    "Риск на сделку": "Risk per trade", "Размер портфеля": "Portfolio size", "Защита счёта": "Account protection",
    "Какие акции можно": "Eligible stocks", "Разрешения": "Permissions", "Внеплановые разборы": "Unscheduled analyses",
    "Риск на сделку до стопа, % капитала": "Risk per trade down to the stop, % of equity",
    "Максимум в одной акции, % капитала": "Maximum in one stock, % of equity",
    "Максимум позиций одновременно": "Maximum simultaneous positions",
    "Свободные деньги: если больше — аналитик ищет ещё акции, $": "Free cash: if above this, the analyst looks for more stocks, $",
    "Максимум в одном секторе, % капитала": "Maximum in one sector, % of equity",
    "Дневной убыток: новых покупок сегодня нет, %": "Daily loss: no new buys today, %",
    "Просадка от пика: пауза новых покупок, %": "Drawdown from peak: pause new buys, %",
    "Просадка от пика: закрыть все позиции, %": "Drawdown from peak: close all positions, %",
    "Минимальная цена акции, $": "Minimum stock price, $",
    "Минимальный средний оборот за день, $": "Minimum average daily turnover, $",
    "Первые N минут после открытия биржи — никаких покупок": "First N minutes after the exchange opens — no buys",
    "Не входить за N торговых дней до отчёта": "Do not enter within N trading days before earnings",
    "Стоп не дальше N% от входа (и отступ трейлинга)": "Stop no further than N% from entry (and the trailing distance)",
    "Разрешены дробные акции": "Fractional shares allowed",
    "Разрешено докупать позицию ниже средней цены покупки": "Averaging down allowed (adding below the average cost)",
    "Минимальная сумма покупки, $": "Minimum buy amount, $",
    "Внеплановый разбор при движении позиции на N% от вчерашнего закрытия": "Unscheduled analysis when a position moves N% from yesterday's close",
    "Максимум внеплановых разборов в день (0 — выключены)": "Maximum unscheduled analyses per day (0 — off)",
    "Внеплановый разбор при важной новости по позиции": "Unscheduled analysis on important news about a position",
    "Доля риска на сделку в зависимости от уверенности аналитика": "Share of risk per trade by analyst conviction",
    "Целевая доля позиции в зависимости от уверенности аналитика, % капитала": "Target position weight by analyst conviction, % of equity",
    # playbook
    "← текущий плейбук": "← current playbook", "от": "from",
    "Рабочая памятка аналитика: что работает, чего избегать, правила входа и выхода. Собирается из разборов закрытых сделок раз в неделю (в последнюю сессию недели) и читается каждым утренним разбором. Плейбук не может отменить твои лимиты.":
        "The analyst's working notes: what works, what to avoid, entry and exit rules. Built from reviews of closed trades once a week (on the last session of the week) and read at every morning analysis. The playbook cannot override your limits.",
    "Плейбука пока нет — он появится после первой недели торговли и первых закрытых сделок.":
        "No playbook yet — it appears after the first week of trading and the first closed trades.",
    "Прошлые версии": "Past versions", "Разборы закрытых сделок": "Reviews of closed trades",
    # runs
    "← все разборы": "← all analyses", "Аналитик работал": "The analyst worked", "мин,": "min,", "шагов.": "steps.",
    "Повод:": "Trigger:", "Решения не исполнены:": "Decisions not executed:",
    "Что сделала система с решениями": "What the system did with the decisions",
    "Решение": "Decision", "Итог": "Outcome", "Причина": "Reason", "✓ принято": "✓ approved", "✕ отклонено": "✕ rejected",
    "Решения ещё не исполнялись — исполнение после открытия рынка, когда закончится окно без покупок (страница «Лимиты»).":
        "Decisions have not been executed yet — execution comes after the market opens, once the no-buy window ends (see the “Limits” page).",
    "Разборы сделок": "Trade reviews", "Текст разбора не записан.": "The analysis text was not saved.",
    "Утренний — каждый торговый день перед открытием. Внеплановый — во время сессии, когда по позиции сильное движение или важная новость. Вечерний — после закрытия: честный разбор закрытых сделок, раз в неделю — обновление плейбука.":
        "Morning — every trading day before the open. Unscheduled — during the session, when a position moves sharply or there is important news. Evening — after the close: an honest review of closed trades, and once a week a playbook update.",
    "принято": "approved", "отклонено": "rejected", "готов": "ready", "идёт…": "running…",
    "Разборов пока нет.": "No analyses yet.",
    "Утренний разбор": "Morning analysis", "Внеплановый разбор": "Unscheduled analysis", "Вечерний разбор": "Evening analysis",
    # stock
    "← сделки": "← trades", "Позиция": "Position", "акц.": "sh.", "средняя": "average", "трейлинг": "trailing",
    "фиксированный": "fixed", "Сейчас позиции нет.": "No position right now.", "Решения аналитика": "Analyst decisions",
    "Исполнения": "Fills", "Тип": "Type", "Комиссия": "Commission",
    "Трейлинг поднимал стоп": "Trailing raised the stop", "(максимум": "(high",
    "покупка": "buy", "стоп": "stop", "цель": "target", "продажа": "sell",
    "Покупка": "Buy", "Докупка": "Add", "Продажа": "Sell", "Держать": "Hold",
    # trades
    "Закрытые сделки": "Closed trades", "Прибыльных": "Profitable", "из": "of", "· итог": "· total",
    "· вложено": "· invested", "· выход:": "· exit:", "Тезис": "Thesis", "Разбор будет вечером.": "The review comes in the evening.",
    "Открыта": "Opened", "Закрыта": "Closed", "Вложено": "Invested", "Выход": "Exit", "Урок": "Lesson",
    "тезис": "thesis", "разбор вечером": "review in the evening", "Закрытых сделок пока нет.": "No closed trades yet.",
    "Все решения аналитика": "All analyst decisions",
    "Покупки, докупки и продажи — включая отклонённые риск-движком.": "Buys, adds and sells — including those rejected by the risk engine.",
    "Решений пока нет.": "No decisions yet.",
    "верный": "correct", "частично верный": "partly correct", "ошибочный": "wrong", "не успел проявиться": "had no time to play out",
    # decision / review cards
    "Вход": "Entry", "Трейлинг": "Trailing", "Горизонт": "Horizon", "дн.": "d.", "Уверенность": "Conviction",
    "Размер": "Size", "Сектор": "Sector", "Катализатор": "Catalyst",
    "Тезис ошибочен, если": "The thesis is wrong if", "Риски": "Risks", "Источники": "Sources",
    "Риск-движок:": "Risk engine:", "по рынку": "at market", "лимит": "limit", "Что изменилось": "What changed",
    "Что произошло.": "What happened.", "Исполнение.": "Execution.", "Что упустил.": "What was missed.", "Урок.": "Lesson.",
    # events
    "Аналитик начал разбор": "Analyst started the analysis", "Аналитик закончил разбор": "Analyst finished the analysis",
    "Отчёт аналитика принят к исполнению": "Analyst report accepted for execution",
    "Отчёт аналитика с ошибкой формата": "Analyst report has a format error", "День пропущен": "Day skipped",
    "Ордер выставлен": "Order placed", "Ордер изменён": "Order modified", "Ордер отменён": "Order cancelled",
    "Ордер истёк": "Order expired", "Ордер отклонён": "Order rejected", "Исполнение": "Fill",
    "Стоп и цель активны": "Stop and target active", "Трейлинг поднял стоп": "Trailing raised the stop",
    "Лимиты изменены": "Limits changed", "Режим изменён": "Mode changed", "Пополнение счёта": "Account deposit",
    "Вывод со счёта": "Account withdrawal", "Запрошен внеплановый разбор": "Unscheduled analysis requested",
    "Проверены новости": "News checked", "Важная новость по позиции": "Important news on a position",
    "Вечерний разбор не нужен": "Evening analysis not needed",
    # reasons and modes stored by the system
    "пауза с сайта": "paused from the site", "возобновлено с сайта": "resumed from the site",
    "аварийная кнопка на сайте": "emergency button on the site", "инициализация": "initialization",
    "аналитик не успел к сроку": "the analyst missed the deadline",
    "аналитик не записал report.json": "the analyst did not write report.json",
    "нет закрытых сделок, не конец недели": "no closed trades, not the end of the week",
    "рынок закрыт": "market closed",
    "позиции нет — продавать нечего": "no position — nothing to sell",
    "доля меньше одной акции (дробные выключены)": "share is less than one stock (fractional disabled)",
    "продажа разрешена": "sell allowed", "позиции нет": "no position", "держим без изменений": "holding unchanged",
    "нет цены — стоп и цель не меняю": "no price — stop and target unchanged",
    "изменение стопа/цели разрешено": "stop/target change allowed",
    "акция уже в портфеле — для докупки используйте ADD": "stock already in the portfolio — use ADD to add to it",
    "позиции нет — для новой покупки используйте BUY": "no position — use BUY for a new purchase",
    "по акции уже есть неисполненная заявка": "there is already an open order for this stock",
    "нет актуальной цены": "no current price",
    "нет данных об обороте — ликвидность не проверена": "no turnover data — liquidity not checked",
    "дата отчёта неизвестна": "earnings date unknown",
    "лимитная цена ниже половины рыночной — похоже на ошибку": "limit price is below half the market price — looks like a mistake",
    "цель не выше входа": "target is not above entry",
    "уровень включения трейлинга не выше входа": "trailing activation level is not above entry",
    "риск на сделку": "risk per trade", "размер позиции": "position size", "свободные деньги": "free cash",
    "целевая доля": "target weight",
}

# (regex, English template) for system messages that carry numbers and names.
PATTERNS = [
    (r"исполнение через (\d+) минут после открытия", r"execution \1 minutes after the open"),
    (r"шлюз недоступен с (.+)", r"gateway unreachable since \1"),
    (r"ошибка брокера (.+?): (.*)", r"broker error \1: \2"),
    (r"позиции совпадают; деньги отличаются на (.+)", r"positions match; cash differs by \1"),
    (r"позиции расходятся со счётом: (.*)", r"positions differ from the account: \1"),
    (r"позиции снова совпадают с IBKR", r"positions match IBKR again"),
    (r"расхождение позиций со счётом IBKR: (.*)", r"positions differ from the IBKR account: \1"),
    (r"(\S+) журнал ([\d.]+) / IBKR ([\d.]+)", r"\1 journal \2 / IBKR \3"),
    (r"ошибка исполнения: (.*)", r"execution error: \1"),
    (r"просадка (.+?)% ≥ (.+?)%", r"drawdown \1% ≥ \2%"),
    (r"торговля в режиме (\S+)", r"trading is in mode \1"),
    (r"нет цены для позиций: (.*)", r"no price for positions: \1"),
    (r"дневной убыток (.+?) ≥ лимита (.+)", r"daily loss \1 ≥ limit \2"),
    (r"просадка (.+?) ≥ порога паузы (.+)", r"drawdown \1 ≥ pause threshold \2"),
    (r"первые (\d+) мин\. после открытия покупок нет", r"no buys in the first \1 min after the open"),
    (r"отступ трейлинга (.+?)% больше лимита (.+)", r"trailing distance \1% is above the limit \2"),
    (r"новый стоп (.+?) не ниже цены (.+?) — для выхода нужен SELL", r"new stop \1 is not below price \2 — use SELL to exit"),
    (r"стоп можно только поднимать: сейчас (.+?), предложено (.+)", r"the stop can only be raised: now \1, proposed \2"),
    (r"новая цель (.+?) не выше цены (.+)", r"new target \1 is not above price \2"),
    (r"покупки остановлены: (.*)", r"buys are stopped: \1"),
    (r"цена (.+?) ниже минимума (.+)", r"price \1 is below the minimum \2"),
    (r"оборот \$(.+?) млн/день ниже минимума", r"turnover $\1M/day is below the minimum"),
    (r"отчёт компании (.+?) — ближе (\d+) торговых дней", r"company earnings on \1 — closer than \2 trading days"),
    (r"стоп (.+?) не ниже входа (.+)", r"stop \1 is not below entry \2"),
    (r"стоп в (.+?) от входа — дальше лимита (.+)", r"stop is \1 from entry — beyond the limit \2"),
    (r"усреднение вниз запрещено: цена (.+?) ниже средней (.+)", r"averaging down is not allowed: price \1 is below the average \2"),
    (r"достигнут максимум позиций \((\d+)\)", r"maximum positions reached (\1)"),
    (r"не хватает даже на 1 акцию: ограничивает «(.+)»", r"not enough even for 1 share: limited by “\1”"),
    (r"покупка на \$(.+?) меньше минимума \$(.+?) \(ограничивает «(.+)»\)", r"buy of $\1 is below the minimum $\2 (limited by “\3”)"),
    (r"размер ограничен: (.*)", r"size limited by: \1"),
    (r"(.+?) акц\., риск (.+?) капитала", r"\1 sh., risk \2 of equity"),
    (r"сектор (.*)", r"sector \1"),
]
_COMPILED = [(re.compile(p + r"\Z", re.S), r) for p, r in PATTERNS]


def _translate_en(text: str) -> str:
    if text in EN:
        return EN[text]
    for rx, repl in _COMPILED:
        m = rx.match(text)
        if m:
            out = m.expand(repl)
            # translate the captured tails that are themselves known phrases (e.g. "buy is stopped: <reason>")
            for g in m.groups():
                if g and g in EN:
                    out = out.replace(g, EN[g])
            return out
    return text


def t(text):
    """Translate a Russian site string to the current language; anything else passes through."""
    if not isinstance(text, str) or _lang.get() == "ru" or not text:
        return text
    text = text.strip() if text != text.strip() and text.strip() in EN else text
    return _translate_en(text)
