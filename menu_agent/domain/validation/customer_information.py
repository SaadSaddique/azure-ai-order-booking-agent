"""Validation for customer information mapped to ``stg_booking_order``.

the customer name and email are Pydantic types (``CustomerName``, ``CustomerEmail``), the one
definition every channel goes through: typed chat, WhatsApp Flow answers and call transcripts alike. They check the
*form* of a value. Whether a message is a name at all (a role, a greeting, a question) is the model's call
(``name_kind`` in the understanding proposal); ``NOT_A_NAME`` only holds our own words, which are never a name.
"""

import difflib
import re
from typing import Annotated

from email_validator import EmailNotValidError, validate_email
from pydantic import AfterValidator, TypeAdapter, ValidationError

from . import ValidationResult, accepted, rejected


def validate_order_type(value: str) -> ValidationResult:
    normalized = value.strip().lower()
    if normalized in {"menu", "menu catering", "catering"} or "menu" in normalized or "catering" in normalized:
        return accepted("MENU")
    return rejected("Please choose a supported menu catering order type.")


def validate_contact_type(value: str) -> ValidationResult:
    normalized = value.strip().lower()
    if normalized in {"person", "individual"}:
        return accepted("PERSON")
    if normalized in {"company", "corporate", "business"}:
        return accepted("COMPANY")
    return rejected("Please answer Person or Company.")


# ------------------------------------------------------------------------------------------------ name
MAX_NAME_CHARACTERS = 100
MAX_NAME_WORDS = 8
# Our own words: roles, our business, the buttons we show and plain chat replies. Compared with the whole name
# (after a lead-in such as "my name is" and a leading "a", "the" or "my" are taken off), so "Sales Manager"
# is refused but "Ana Lim, Sales" or "Manager Foods Pte Ltd" are not. Every button label the chat shows at the
# name step's neighbours is in here (tests/test_customer_name_and_email.py checks it).
NOT_A_NAME = frozenset({
    # roles
    "sales manager", "manager", "sales", "sales team", "salesperson", "sales person", "sales rep", "staff",
    "admin", "administrator", "agent", "assistant", "bot", "customer", "client", "user", "guest",
    "new customer", "existing customer", "returning customer", "old customer",
    # our business
    "catering", "menu", "menu catering", "order",
    # buttons and contact types
    "i'm a new customer", "i've ordered before", "start a new order", "individual", "person", "company",
    "explore menus", "start an order", "other menus", "all menu groups", "more menu groups", "more menus",
    "business", "corporate", "personal", "confirm", "done", "skip", "continue",
    # chat replies
    "me", "myself", "yes", "no", "ok", "okay", "sure", "thanks", "thank you", "hi", "hello", "hey",
    # placeholders
    "name", "my name", "test", "testing", "null", "none", "nil", "n/a", "na", "unknown", "anonymous", "nobody",
    "someone",
})
_LEAD_IN = re.compile(r"^(?:(?:my|our|the|company'?s?)\s+name\s+is|name\s*(?:is|:|-)|it'?s|it\s+is|this\s+is|"
                      r"i\s+am|i'?m|call\s+me|we\s+are|we'?re)\s+", re.IGNORECASE)
_LEADING_WORD = re.compile(r"^(?:a|an|the|my|our)\s+", re.IGNORECASE)
NAME_NEEDS_LETTERS = "A name needs letters, for example Ana Lim or ABC Pte Ltd."
NAME_IS_EMAIL = "That looks like an email address, not a name."
NAME_IS_PHONE = "That looks like a phone number, not a name."
NAME_IS_QUESTION = "That looks like a question, not a name."
NAME_TOO_LONG = "That's longer than a name. Please send just the name the order should be under."
NAME_IS_OWN_WORD = "That looks like a role or a reply, not a name."


def tidy_name(value: str) -> str:
    """"my name is Ana Lim!" -> "Ana Lim": the lead-in, quotes and closing ",;:!" go; spaces are single. A full
    stop stays: it can belong to the name ("Acme Pte. Ltd.")."""
    text = " ".join(str(value).replace("’", "'").split()).strip(" \"'“”")
    text = _LEAD_IN.sub("", text).strip(" \"'“”")
    return text.rstrip(" ,;:!")


def name_key(value: str) -> str:
    """The name as compared with ``NOT_A_NAME``: lower case, without a leading "a", "the" or "my"."""
    return _LEADING_WORD.sub("", tidy_name(value).casefold()).strip().rstrip(".")


def _check_name(value: str) -> str:
    name = tidy_name(value)
    if "@" in name:
        raise ValueError(NAME_IS_EMAIL)
    if sum(ch.isdigit() for ch in name) >= 6:
        raise ValueError(NAME_IS_PHONE)
    if sum(ch.isalpha() for ch in name) < 2:
        raise ValueError(NAME_NEEDS_LETTERS)
    if name.endswith("?"):
        raise ValueError(NAME_IS_QUESTION)
    if len(name) > MAX_NAME_CHARACTERS or len(name.split()) > MAX_NAME_WORDS:
        raise ValueError(NAME_TOO_LONG)
    if name_key(name) in NOT_A_NAME:
        raise ValueError(NAME_IS_OWN_WORD)
    return name


CustomerName = Annotated[str, AfterValidator(_check_name)]


# ----------------------------------------------------------------------------------------------- email
# Real email providers. A domain close to one of them, but not one of them, is asked back ("ana@gmul.com": "Did you
# mean ana@gmail.com?"), never changed silently (closeness matching replaced a fixed list of slips).
# A provider that looks like another (mail.com, ymail.com, yahoo.co.uk) is listed itself, so it is never "fixed".
KNOWN_PROVIDERS = (
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.com.sg", "yahoo.co.uk", "ymail.com", "rocketmail.com",
    "hotmail.com", "hotmail.co.uk", "hotmail.sg", "outlook.com", "outlook.sg", "live.com", "live.com.sg", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "mail.com", "email.com", "gmx.com", "protonmail.com", "proton.me", "zoho.com",
    "yandex.com", "qq.com", "163.com", "singnet.com.sg", "pacific.net.sg", "starhub.net.sg",
)
SUGGEST_CLOSENESS = 0.8  # difflib ratio: "gmul.com" ~ "gmail.com"; a company's own domain stays well below
# Only providers with a name of 5+ letters are suggested: short ones (me, mac, msn, aol, qq, gmx, mail, live, zoho)
# are a letter away from many real company domains ("abc.com" is not "mac.com"). They stay known, never "fixed".
SUGGESTED_PROVIDERS = tuple(p for p in KNOWN_PROVIDERS if len(p.split(".")[0]) >= 5)
_EMAIL_IN_TEXT = re.compile(r"[^\s@<>(),;:\"']+@[^\s@<>(),;:\"']+")
EMAIL_MISSING = "That doesn't look like an email address. It should look like name@example.com."
EMAIL_TWO = "I see more than one email address. Which one should we use for the order?"
EMAIL_INVALID = "That email address doesn't look right. Please check it, for example name@gmail.com."


def _check_email(value: str) -> str:
    """The one email in the text (a sentence such as "my email is ana@yahoo.com" too), its format checked by
    email-validator (no network lookups); the domain comes back in lower case."""
    found = list(dict.fromkeys(match.rstrip(".") for match in _EMAIL_IN_TEXT.findall(str(value))))
    if not found:
        raise ValueError(EMAIL_MISSING)
    if len(found) > 1:
        raise ValueError(EMAIL_TWO)
    if len(found[0]) > 320:
        raise ValueError(EMAIL_INVALID)
    try:
        return validate_email(found[0], check_deliverability=False).normalized
    except EmailNotValidError as error:
        raise ValueError(EMAIL_INVALID) from error


CustomerEmail = Annotated[str, AfterValidator(_check_email)]


def email_suggestion(email: str) -> str | None:
    """"ana@gmul.com" -> "ana@gmail.com" when the domain is close to a known provider but not one; else None."""
    local, _, domain = str(email).rpartition("@")
    domain = domain.casefold()
    if not local or not domain or domain in KNOWN_PROVIDERS:
        return None
    close = difflib.get_close_matches(domain, SUGGESTED_PROVIDERS, n=1, cutoff=SUGGEST_CLOSENESS)
    return f"{local}@{close[0]}" if close else None


# ---------------------------------------------------------------------------------------- the validators
_NAME = TypeAdapter(CustomerName)
_EMAIL = TypeAdapter(CustomerEmail)


def _reason(error: ValidationError) -> str:
    cause = (error.errors()[0].get("ctx") or {}).get("error")
    return str(cause) if cause else "Please provide a valid value."


def validate_customer_name(value: str) -> ValidationResult:
    try:
        return accepted(_NAME.validate_python(str(value)))
    except ValidationError as error:
        return rejected(_reason(error))


def validate_customer_email(value: str) -> ValidationResult:
    try:
        return accepted(_EMAIL.validate_python(str(value)))
    except ValidationError as error:
        return rejected(_reason(error))
