"""Validation for event and delivery fields mapped to ``stg_booking_order``."""

import re
from datetime import date, time

from . import ValidationResult, accepted, rejected

# an occasion typed as a plain reply ("hi", "ok") or a guest count ("40 people") is not one
_NOT_AN_OCCASION = re.compile(r"^\s*(?:hi|hello|hey|ok|okay|yes|no|sure|thanks|thank you|test|null|none|\d+(?:\s*"
                              r"(?:people|persons|pax|guests|packs))?)\s*[.!]?\s*$", re.IGNORECASE)
NOT_AN_OCCASION = ("That doesn't look like an occasion. For example a birthday, a meeting or a wedding; you can also "
                   "skip it.")


# "my brothers birthday" is saved as "brother's birthday"
_OWNER_WORDS = re.compile(r"^(?:(?:it'?s|it is|for)\s+)?(?:my|our|his|her|their|a|an|the)\s+", re.IGNORECASE)
_PEOPLE = ("brother|sister|mother|father|mom|mum|dad|son|daughter|wife|husband|friend|boss|colleague|grandmother|"
           "grandfather|grandma|grandpa|uncle|aunt|cousin|nephew|niece|baby|child|kid|team|company|parents")
_POSSESSIVE = {"parents": "'"}  # a plural: "parents' anniversary"
_PERSON_EVENT = re.compile(rf"\b({_PEOPLE})s?'?s?\s+(birthday|anniversary|wedding|graduation|farewell|party)\b",
                           re.IGNORECASE)


def tidy_occasion(text: str) -> str:
    """The occasion as it is saved and shown: without "my"/"our" in front, and "brothers birthday" as "brother's
    birthday". The words and their casing are otherwise the customer's own."""
    text = " ".join(str(text or "").split()).strip(" .!")
    text = _OWNER_WORDS.sub("", text)
    text = _PERSON_EVENT.sub(lambda m: f"{m.group(1)}{_POSSESSIVE.get(m.group(1).lower(), chr(39) + 's')} {m.group(2)}",
                             text)
    return text


def validate_occasion(value: str) -> ValidationResult:
    """The occasion in the customer's words (at most 100 characters), not a plain reply or a guest count."""
    if _NOT_AN_OCCASION.match(value or ""):
        return rejected(NOT_AN_OCCASION)
    text = tidy_occasion(value or "")
    if len(text) > 100:
        return rejected("Please give a shorter occasion, for example \"team lunch\".")
    return accepted(text or None)

_MONTH_NAME = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DATE_DMY_PATTERN = re.compile(
    rf"(?<![\w])(?P<day>\d{{1,2}})(?P<separator>[ /-]+)"
    rf"(?P<month>\d{{1,2}}|{_MONTH_NAME})(?P=separator)"
    rf"(?P<year>\d{{4}})(?![\w])",
    re.IGNORECASE,
)
_DATE_YMD_PATTERN = re.compile(
    r"(?<![\w])(?P<year>\d{4})(?P<separator>[-/ ])"
    r"(?P<month>\d{1,2})(?P=separator)(?P<day>\d{1,2})(?![\w])"
)
_TIME_PATTERN = re.compile(
    r"(?<![\w])(?P<hour>\d{1,2})(?:(?P<separator>[:.])(?P<minute>\d{2}))?"
    r"\s*(?P<meridiem>a\.?\s*m\.?|p\.?\s*m\.?)?(?![\w])",
    re.IGNORECASE,
)


def _date_matches(value: str) -> list[re.Match[str]]:
    return [
        *list(_DATE_DMY_PATTERN.finditer(value)),
        *list(_DATE_YMD_PATTERN.finditer(value)),
    ]


def _has_malformed_date_continuation(value: str, match: re.Match[str]) -> bool:
    suffix = value[match.end() :]
    return bool(
        re.match(r"\s*/\s*(?:\d|$)", suffix)
        or re.match(r"\s*-\s*\d", suffix)
        or re.match(r"\s+\d", suffix)
    )


def _is_direct_customer_expression(value: str, match: re.Match[str]) -> bool:
    """Allow a complete value or a small syntactic wrapper, not a substring."""
    prefix = value[: match.start()].strip().casefold()
    suffix = value[match.end() :].strip().casefold()
    if not prefix:
        return not suffix or bool(re.fullmatch(r"[.!]+", suffix))
    if prefix not in {"at", "on"}:
        return False
    return bool(re.fullmatch(r",?\s*please[.!]?", suffix))


def parse_customer_date(value: str) -> str | None:
    """Parse one explicit customer date and return the stored ISO date."""
    if not isinstance(value, str) or not value.strip():
        return None
    matches = _date_matches(value)
    if len(matches) != 1:
        return None
    if (
        _has_malformed_date_continuation(value, matches[0])
        or not _is_direct_customer_expression(value, matches[0])
    ):
        return None
    parts = matches[0].groupdict()
    month_value = parts["month"].casefold()
    if month_value.isdigit():
        month = int(month_value)
    else:
        month = {
            "jan": 1, "january": 1, "feb": 2, "february": 2,
            "mar": 3, "march": 3, "apr": 4, "april": 4,
            "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
            "aug": 8, "august": 8, "sep": 9, "sept": 9,
            "september": 9, "oct": 10, "october": 10,
            "nov": 11, "november": 11, "dec": 12, "december": 12,
        }.get(month_value)
        if month is None:
            return None
    try:
        return date(int(parts["year"]), month, int(parts["day"])).isoformat()
    except (TypeError, ValueError):
        return None


def parse_customer_time(value: str) -> str | None:
    """Parse one explicit customer time and return the stored HH:MM value.

    Bare ``HH:MM`` keeps the existing 24-hour interpretation. A meridiem is
    required for 12-hour input, and embedded, wrapped-with-extra-text, or
    multi-time messages fail closed instead of saving a partial extraction.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    matches = list(_TIME_PATTERN.finditer(value))
    if len(matches) != 1 or "?" in value:
        return None
    match = matches[0]
    if not _is_direct_customer_expression(value, match):
        return None

    parts = match.groupdict()
    hour = int(parts["hour"])
    minute = int(parts["minute"] or 0)
    meridiem = parts["meridiem"]
    if not meridiem and parts["minute"] is None:
        return None
    if minute > 59:
        return None
    if meridiem:
        if hour < 1 or hour > 12:
            return None
        normalized_meridiem = re.sub(r"[.\s]", "", meridiem).casefold()
        if normalized_meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif hour > 23:
        return None
    try:
        return time(hour, minute).strftime("%H:%M")
    except ValueError:
        return None


def time_input_needs_clarification(value: str) -> bool:
    """Return whether a time message contains ambiguity rather than one value."""
    if not isinstance(value, str):
        return False
    matches = list(_TIME_PATTERN.finditer(value))
    return bool(
        "?" in value
        or len(matches) > 1
        or (
            len(matches) == 0
            and re.search(r"\b(?:or|between|from)\b", value, re.IGNORECASE)
            and re.search(
                r"\b(?:am|pm|a\.\s*m\.?|p\.\s*m\.?|morning|afternoon|evening|night)\b",
                value,
                re.IGNORECASE,
            )
        )
        or (
            len(matches) == 1
            and not _is_direct_customer_expression(value, matches[0])
        )
    )



def date_input_has_malformed_continuation(value: str) -> bool:
    """Return whether a detected date has an attached extra numeric segment."""
    if not isinstance(value, str):
        return False
    matches = _date_matches(value)
    return len(matches) == 1 and _has_malformed_date_continuation(value, matches[0])


def validate_optional_text(value: str, field_label: str, max_length: int) -> ValidationResult:
    value = value.strip()
    if value.lower() in {"skip", "none", "no", "n/a", "not applicable"}:
        return accepted(None)
    if not value or len(value) > max_length:
        return rejected(f"Please provide a valid {field_label}, or say skip.")
    return accepted(value)


def validate_iso_date(value: str, field_label: str = "date", *, required: bool = False) -> ValidationResult:
    value = value.strip()
    if not value and not required:
        return accepted(None)
    try:
        date.fromisoformat(value)
    except ValueError:
        return rejected(f"Please provide a valid {field_label}.")
    return accepted(value)


def validate_iso_time(value: str, field_label: str = "time", *, required: bool = False) -> ValidationResult:
    value = value.strip()
    if not value and not required:
        return accepted(None)
    try:
        time.fromisoformat(value)
    except ValueError:
        return rejected(f"Please provide a valid {field_label}.")
    return accepted(value)


def validate_positive_integer(value: int | str, field_label: str) -> ValidationResult:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return rejected(f"Please provide {field_label} as a whole number.")
    if parsed <= 0:
        return rejected(f"Please provide {field_label} as a positive whole number.")
    return accepted(parsed)


def validate_boolean(value: bool | str) -> ValidationResult:
    if isinstance(value, bool):
        return accepted(value)
    normalized = re.sub(r"[.!?]+$", "", str(value).strip().casefold()).strip()
    if normalized in {"yes", "y", "true"}:
        return accepted(True)
    if normalized in {"no", "n", "false"}:
        return accepted(False)
    return rejected("Please answer Yes or No, or say skip.")


def validate_delivery_type(value: str) -> ValidationResult:
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized in {"delivery", "deliver"}:
        return accepted("DELIVERY")
    if normalized in {"self_collect", "selfcollect", "collect", "collection"}:
        return accepted("SELF_COLLECT")
    return rejected("Please choose Delivery or Self-collect.")
