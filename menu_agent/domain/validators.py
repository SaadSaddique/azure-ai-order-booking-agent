"""Business-policy validation: calendar, time wording and cross-field rules.

Single-field format validation stays in ``menu_agent.domain.validation`` (reused by
``field_specs``). This module adds the rules that need the date, the
timezone or other fields, plus the configurable business policy.

Every rule that the business has not fixed is configurable through a
``MENU_AGENT_*`` environment variable, and the default keeps the behaviour the
agent already had (see ``audit/implementation-plan/phase-6``).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import fulfilment
from .budget import parse_budget


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else default


@dataclass(frozen=True)
class BusinessPolicy:
    """Configurable rules. Defaults = current behaviour (decisions pending)."""

    # Owner rules 3 days' notice for the event and the delivery/collection date (preparation),
    # and nothing after 19:30 (the kitchen and the system close then; the business delivers, it does not serve).
    min_lead_days: int = 3                   # event and fulfilment date >= N working days after today
    holidays: tuple[str, ...] = ()           # dates (YYYY-MM-DD) that are not working days
    max_lead_days: int = 365                 # bookings up to 12 months ahead (0 = no limit)
    latest_time: str = "19:30"               # latest eating and delivery/collection time
    earliest_time: str = "07:00"             # earliest eating and delivery/collection time
    require_fulfilment_date: bool = False    # delivery/collection date mandatory
    require_collection_time: bool = False    # self-collection time mandatory
    require_delivery_contact: bool = False   # delivery contact name and phone (and the billing phone) mandatory
    require_phones: bool = True              # billing and delivery phone mandatory
    time_before_eating: bool = True          # delivery/collection time not after eating time (same day)
    min_packs: int = 10                      # from 10 guests (0 = no limit)
    max_packs: int = 0                       # no maximum ( 200 removed; 0 = no limit)
    min_budget: float = 5                    # budget per guest from $5 to $50 (0 = no limit)
    max_budget: float = 50
    confirm_packs_above: int = 1000          # ask the customer to confirm unusually large counts
    no_lift_surcharge: float = 0             # a delivery to a venue without a lift, before GST
    buffet_delivery_fee: float = 0           # a buffet menu's delivery fee, before GST
    small_delivery_fee: float = 0            # a mini buffet, bento or packed meal's delivery fee, before GST

    @classmethod
    def from_env(cls) -> BusinessPolicy:
        return cls(
            min_lead_days=_int("MENU_AGENT_MIN_LEAD_DAYS", 3),
            max_lead_days=_int("MENU_AGENT_MAX_LEAD_DAYS", 365),
            latest_time=os.getenv("MENU_AGENT_LATEST_TIME", "").strip() or "19:30",
            earliest_time=os.getenv("MENU_AGENT_EARLIEST_TIME", "").strip() or "07:00",
            require_fulfilment_date=_flag("MENU_AGENT_REQUIRE_FULFILMENT_DATE"),
            require_collection_time=_flag("MENU_AGENT_REQUIRE_COLLECTION_TIME"),
            require_delivery_contact=_flag("MENU_AGENT_REQUIRE_DELIVERY_CONTACT"),
            require_phones=os.getenv("MENU_AGENT_REQUIRE_PHONES", "true").strip().lower()
            not in {"0", "false", "no", "off"},
            time_before_eating=os.getenv("MENU_AGENT_TIME_BEFORE_EATING", "true").strip().lower()
            not in {"0", "false", "no", "off"},
            min_packs=_int("MENU_AGENT_MIN_PACKS", 10),
            max_packs=_int("MENU_AGENT_MAX_PACKS", 0),
            min_budget=_int("MENU_AGENT_MIN_BUDGET", 5),
            max_budget=_int("MENU_AGENT_MAX_BUDGET", 50),
            confirm_packs_above=_int("MENU_AGENT_CONFIRM_PACKS_ABOVE", 1000),
            no_lift_surcharge=_int("MENU_AGENT_NO_LIFT_SURCHARGE", 0),
            buffet_delivery_fee=_int("MENU_AGENT_BUFFET_DELIVERY_FEE", 0),
            small_delivery_fee=_int("MENU_AGENT_SMALL_DELIVERY_FEE", 0),
            holidays=tuple(part.strip() for part in os.getenv("MENU_AGENT_HOLIDAYS", "").split(",") if part.strip()),
        )


def policy() -> BusinessPolicy:
    return BusinessPolicy.from_env()


def today() -> date:
    """Current date in the configured business timezone (``MENU_AGENT_TIMEZONE``)."""
    from .context import current_timezone  # lazy: context imports field_specs

    return datetime.now(ZoneInfo(current_timezone())).date()


# --------------------------------------------------------------------------
# Wording that needs normalisation or clarification (never guessed)
# --------------------------------------------------------------------------

_EXACT_TIME_WORDS = {"noon": "12:00", "12 noon": "12:00", "midday": "12:00", "12 midday": "12:00",
                     "midnight": "00:00", "12 midnight": "00:00"}
_VAGUE_TIME = re.compile(
    r"\b(?:morning|afternoon|evening|night|lunch\s*time|lunchtime|lunch|dinner\s*time|dinnertime|"
    r"breakfast|tea\s*time|early|late|asap|soon)\b",
    re.IGNORECASE,
)
_MONTHS = r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
_YEARLESS = re.compile(
    rf"^\s*(?:on\s+)?(?:\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?(?:{_MONTHS})|(?:{_MONTHS})\s+\d{{1,2}}(?:st|nd|rd|th)?"
    r"|\d{1,2}\s*[/.-]\s*\d{1,2})\s*[.!]?\s*$",
    re.IGNORECASE,
)
_RELATIVE_DATE = re.compile(
    r"\b(?:today|tomorrow|tonight|yesterday|next|this|coming|weekend|monday|tuesday|wednesday|thursday|friday|"
    r"saturday|sunday|in\s+\d+\s+(?:days?|weeks?))\b",
    re.IGNORECASE,
)

VAGUE_TIME_MESSAGE = ("Please give an exact time, for example 12:30 or 7 pm, so we don't have to guess "
                      "what \"{word}\" means.")
def earliest_date(now: date | None = None, rules: BusinessPolicy | None = None) -> date:
    """The earliest event or delivery date, N working
    days after today (``MENU_AGENT_MIN_LEAD_DAYS``, 3). Today is not counted; Saturday, Sunday and the dates in
    ``MENU_AGENT_HOLIDAYS`` are not working days. A weekend date after that is accepted."""
    rules = rules or policy()
    day, left = now or today(), rules.min_lead_days
    while left > 0:
        day += timedelta(days=1)
        if day.weekday() < 5 and day.isoformat() not in rules.holidays:
            left -= 1
    return day


def notice_problem(what: str, earliest: date, rules: BusinessPolicy) -> str:
    """why a date is too soon."""
    return (f"Orders need at least {rules.min_lead_days} working days' notice (Monday to Friday) for preparation, so "
            f"the earliest {what} date is {in_words(earliest)}.")


def in_words(day: date) -> str:
    """"10 December 2026", never "10/12/2026", which a call's voice read as 12 October."""
    return f"{day.day} {day.strftime('%B %Y')}"


def example_date() -> str:
    """a date to show in examples that is always ahead (a month from today), never a past one."""
    return in_words(today() + timedelta(days=30))


YEARLESS_MESSAGE = "Please include the year as well, for example 25 November 2026."
RELATIVE_DATE_MESSAGE = ("Please give the full date, for example 25 November 2026, so we don't have to guess "
                         "which day you mean.")


_ORDINAL = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.IGNORECASE)
_SPACED_COLON = re.compile(r"(\d)\s*([:.])\s*(\d)")


def normalize_date_text(value: str) -> str:
    """"30th  nov 2026" -> "30 nov 2026" (spacing and ordinals only; nothing is guessed)."""
    return _ORDINAL.sub(r"\1", re.sub(r"\s+", " ", value)).strip()


def normalize_time_text(value: str) -> str:
    """"19: 30" -> "19:30" (spacing only)."""
    return _SPACED_COLON.sub(r"\1\2\3", re.sub(r"\s+", " ", value)).strip()


_MONTH_NUMBER = {name: i for i, names in enumerate(
    (("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"), ("may",), ("jun", "june"),
     ("jul", "july"), ("aug", "august"), ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
     ("dec", "december")), start=1) for name in names}
_DAY_MONTH_YEAR = re.compile(r"^\s*(?:on\s+)?(\d{1,2})\s*(?:[/.-]\s*(\d{1,2})\s*[/.-]|\s+(?:of\s+)?([a-z]+)\s*,?\s*)"
                             r"(\d{4})\s*[.!]?\s*$", re.IGNORECASE)
_HH_MM = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*$")


def impossible_date_problem(value: str) -> str | None:
    """A complete day-month-year that does not exist (31 Nov) gets a precise message."""
    import calendar

    match = _DAY_MONTH_YEAR.match(normalize_date_text(value))
    if not match:
        return None
    day, month_num, month_name, year = match.groups()
    month = int(month_num) if month_num else _MONTH_NUMBER.get((month_name or "").lower())
    if not month or not 1 <= month <= 12:
        return None
    days = calendar.monthrange(int(year), month)[1]
    if int(day) > days or int(day) == 0:
        return (f"That date doesn't exist: {calendar.month_name[month]} {year} has {days} days. "
                "Please check the day.")
    return None


def impossible_time_problem(value: str) -> str | None:
    match = _HH_MM.match(normalize_time_text(value))
    if match and (int(match.group(1)) > 23 or int(match.group(2)) > 59):
        return "That time doesn't exist: hours go from 00 to 23 and minutes from 00 to 59, for example 19:30."
    return None


def exact_time_word(value: str) -> str | None:
    return _EXACT_TIME_WORDS.get(re.sub(r"[^a-z0-9 ]", "", value.lower()).strip())


def vague_time_word(value: str) -> str | None:
    match = _VAGUE_TIME.search(value)
    return match.group(0) if match and not re.search(r"\d", value) else None


_MONTH_NUMBER = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_DAY_MONTH = re.compile(rf"^\s*(?:on\s+)?(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTHS})\s*[.!]?\s*$", re.IGNORECASE)
_MONTH_DAY = re.compile(rf"^\s*(?:on\s+)?({_MONTHS})\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*[.!]?\s*$", re.IGNORECASE)


def upcoming_date(value: str, now: date | None = None) -> date | None:
    """"26 december" or "Dec 26" as the next such day (this year, else next
    year), for the customer to confirm; None for anything else (numbers like 26/12 are not guessed)."""
    match = _DAY_MONTH.match(value or "")
    day, month = (match.group(1), match.group(2)) if match else (None, None)
    if match is None:
        match = _MONTH_DAY.match(value or "")
        day, month = (match.group(2), match.group(1)) if match else (None, None)
    if match is None:
        return None
    number = _MONTH_NUMBER[month.lower()[:3]]
    start = now or today()
    for year in (start.year, start.year + 1):
        try:
            found = date(year, number, int(day))
        except ValueError:
            continue
        if found >= start:
            return found
    return None


def date_wording_problem(value: str) -> str | None:
    """Clarification for impossible, yearless or relative dates (applied when parsing failed)."""
    impossible = impossible_date_problem(value)
    if impossible:
        return impossible
    if _YEARLESS.match(value):  # the example is always an upcoming date
        return YEARLESS_MESSAGE.replace("25 November 2026", example_date())
    if _RELATIVE_DATE.search(value):
        return RELATIVE_DATE_MESSAGE.replace("25 November 2026", example_date())
    return None


# --------------------------------------------------------------------------
# Calendar and cross-field rules on normalised (ISO) values
# --------------------------------------------------------------------------


def _as_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)) if value not in (None, "") else None
    except ValueError:
        return None


def _as_minutes(value: Any) -> int | None:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", str(value or ""))
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def _fulfilment_word(state: Mapping[str, Any]) -> str:
    return "collection" if state.get("delivery_type") == "SELF_COLLECT" else "delivery"


def value_problem(field: str, value: Any, state: Mapping[str, Any], rules: BusinessPolicy | None = None) -> str | None:
    """Business-rule problem for one normalised value in the context of ``state``."""
    rules = rules or policy()
    now = today()
    if field == "delivery_type" and str(value).upper() == "SELF_COLLECT":
        problem = fulfilment.switch_problem(state)
        if problem:
            return problem
    if field == "packs_count" and str(value).isdigit():
        count = int(value)
        if rules.min_packs and count < rules.min_packs:
            return f"Orders start from {rules.min_packs} guests. How many guests will there be?"
        if rules.max_packs and count > rules.max_packs:
            return (f"I can take orders for up to {rules.max_packs:,} guests here. For larger events our team "
                    "will help directly; how many guests should I note?")
    if field == "budget_per_pax":  # "20" or "20-25" (a range's top end is checked)
        budget = parse_budget(str(value))
        if budget and rules.min_budget and budget.high < rules.min_budget:
            return (f"Budgets start from ${rules.min_budget:g} per guest. Please give a budget of "
                    f"${rules.min_budget:g} or more.")
        if budget and rules.max_budget and budget.high > rules.max_budget:
            return (f"I can take budgets up to ${rules.max_budget:g} per guest. Please give a budget of "
                    f"${rules.max_budget:g} or less.")
    if field == "event_date":
        day = _as_date(value)
        if day is None:
            return None
        if day < now:
            return "The event date can't be in the past. Please provide an upcoming date."
        earliest = earliest_date(now, rules)
        if day < earliest:
            return notice_problem("event", earliest, rules)
        latest = now + timedelta(days=rules.max_lead_days)
        if rules.max_lead_days and day > latest:
            return (f"We take bookings up to {_ahead(rules.max_lead_days)} ahead, so the latest event date is "
                    f"{in_words(latest)}. For an event further away, our team will be glad to help.")
    if field == "delivery_date":
        day = _as_date(value)
        event = _as_date(state.get("event_date"))
        word = _fulfilment_word(state)
        if day is None:
            return None
        if day < now:
            return f"The {word} date can't be in the past."
        earliest = earliest_date(now, rules)
        if day < earliest:  # the same notice as the event date
            return notice_problem(word, earliest, rules)
        if event is not None and day > event:
            return f"The {word} date can't be after the event date ({in_words(event)})."
    if field in {"delivery_time_from", "eating_time"}:
        latest, given = _as_minutes(rules.latest_time), _as_minutes(value)
        what = "eating" if field == "eating_time" else _fulfilment_word(state)
        if latest is not None and given is not None and given > latest:
            return (f"Our kitchen closes at {_spoken(latest)}, so the latest {what} time is {_spoken(latest)}. "
                    f"Please give a time at or before {_spoken(latest)}.")
        earliest = _as_minutes(rules.earliest_time)
        if earliest is not None and given is not None and given < earliest:
            return (f"The earliest {what} time is {_spoken(earliest)}. Please give a time from {_spoken(earliest)} "
                    f"to {_spoken(latest) if latest is not None else 'the evening'}.")
    if field in {"delivery_time_from", "eating_time"} and rules.time_before_eating:
        start = _as_minutes(value if field == "delivery_time_from" else state.get("delivery_time_from"))
        eating = _as_minutes(value if field == "eating_time" else state.get("eating_time"))
        same_day = state.get("delivery_date") in (None, "") or state.get("delivery_date") == state.get("event_date")
        # (was "at least 1 hour before eating" for a delivery): a delivery or
        # collection time is only "not after the eating time"; how long before is the menu's rule
        if start is not None and eating is not None and same_day and start > eating:
            word = _fulfilment_word(state)
            return (f"The {word} time ({_hhmm(start)}) is after the eating time ({_hhmm(eating)}). "
                    f"Please give a {word} time at or before the eating time.")
    return None


def _ahead(days: int) -> str:
    """365 -> "12 months", 180 -> "180 days"."""
    return f"{days // 365 * 12} months" if days % 365 == 0 else f"{days} days"


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _spoken(minutes: int) -> str:
    """19:30 -> "7:30 pm"."""
    hour, minute = divmod(minutes, 60)
    shown = hour % 12 or 12
    return f"{shown}:{minute:02d} {'am' if hour < 12 else 'pm'}" if minute else f"{shown} {'am' if hour < 12 else 'pm'}"


CHECKED_FIELDS = ("event_date", "delivery_date", "delivery_time_from", "eating_time")


def cross_field_problems(state: Mapping[str, Any], rules: BusinessPolicy | None = None) -> list[tuple[str, str]]:
    """(field, message) for every stored value that breaks a business rule now."""
    rules = rules or policy()
    problems = []
    for field in CHECKED_FIELDS:
        if state.get(field) not in (None, ""):
            message = value_problem(field, state[field], state, rules)
            if message:
                problems.append((field, message))
    return problems
