"""Validation for billing information mapped to ``stg_booking_order``.

* billing attention: the same rules as the customer name (``CustomerName``);
* phones: Singapore numbers only (was Singapore and Pakistan; ``MENU_AGENT_PHONE_COUNTRIES``
  can still add countries, e.g. "SG,PK"), read by Google's phone-number
  library and saved as +6591234567; a mobile goes to the booking's mobile column, a landline to its phone column;
* billing address: one answer, split into the booking's parts (block / house no., street, building, floor, unit).
  The block or house number and the street are required; the postal code is its own question.
"""

import os
import re
from dataclasses import dataclass

import phonenumbers

from . import ValidationResult, accepted, rejected
from .customer_information import validate_customer_name


def validate_optional_text(value: str, field_label: str, max_length: int) -> ValidationResult:
    value = value.strip()
    if value.lower() in {"skip", "none", "no", "n/a", "not applicable"}:
        return accepted(None)
    if len(value) > max_length:
        return rejected(f"Please provide a shorter {field_label}.")
    return accepted(value)


def validate_billing_attention(value: str) -> ValidationResult:
    """who the bill is addressed to is a name, checked like the customer name."""
    return validate_customer_name(value)


# ------------------------------------------------------------------------------------------------ phones
PHONE_COUNTRIES_SETTING = "MENU_AGENT_PHONE_COUNTRIES"
PHONE_MESSAGE = "Please give a Singapore number (8 digits, for example 9123 4567)."
PHONE_MESSAGE_WITH_PK = ("Please give a Singapore number (8 digits, for example 9123 4567) or a Pakistan number "
                         "starting with 0 or +92 (for example 0300 1234567).")


def phone_countries() -> tuple[str, ...]:
    """Allowed countries (default Singapore only)."""
    raw = os.getenv(PHONE_COUNTRIES_SETTING, "").strip() or "SG"
    return tuple(code.strip().upper() for code in raw.split(",") if code.strip())


def _local_format(digits: str, region: str) -> bool:
    """a number without a country code is read for a country only in the way people
    there write it: with the country's leading 0 (Pakistan: 0300 1234567) or without one (Singapore: 9123 4567)."""
    prefix = phonenumbers.PhoneMetadata.metadata_for_region(region).national_prefix or ""
    return digits.startswith(prefix) if prefix else not digits.startswith("0")


def _parse_phone(text: str) -> phonenumbers.PhoneNumber | None:
    """The number as one of the allowed countries reads it, or None. With a country code (+92, 0092) it must be a
    valid number of an allowed country; without one it must be in that country's local format, and a number that
    fits two allowed countries is not guessed."""
    countries = phone_countries()
    text = str(text or "").strip()
    compact = re.sub(r"[\s().-]", "", text)
    if compact.startswith("00"):
        text, compact = "+" + compact[2:], "+" + compact[2:]
    regions: list[str | None] = [None] if compact.startswith("+") else \
        [r for r in countries if _local_format(re.sub(r"\D", "", compact), r)]
    found = []
    for region in regions:
        try:
            number = phonenumbers.parse(text, region)
        except phonenumbers.NumberParseException:
            continue
        if phonenumbers.is_valid_number(number) and phonenumbers.region_code_for_number(number) in countries:
            found.append(number)
    return found[0] if len(found) == 1 else None


def validate_phone(value: str, label: str = "phone number") -> ValidationResult:
    result = validate_optional_text(value, label, 50)
    if not result.valid or not result.value:
        return result
    number = _parse_phone(result.value)
    if number is None:
        return rejected(PHONE_MESSAGE_WITH_PK if "PK" in phone_countries() else PHONE_MESSAGE)
    return accepted(phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164))


def is_mobile(value: str | None) -> bool:
    """A saved number (+6591234567) that is a mobile: it goes to the booking's mobile column."""
    number = _parse_phone(str(value or ""))
    return number is not None and phonenumbers.number_type(number) == phonenumbers.PhoneNumberType.MOBILE


# ------------------------------------------------------------------------------------------------ postal
def validate_postal_code(value: str) -> ValidationResult:
    value = value.strip()
    if not re.fullmatch(r"\d{6}", value):
        return rejected("A Singapore postal code has 6 digits, for example 018956.")  # says what is needed
    return accepted(value)


# ----------------------------------------------------------------------------------------------- address
@dataclass(frozen=True)
class AddressParts:
    """A Singapore address as the booking stores it. ``line`` is how we save and show it."""
    block_no: str | None = None      # block or house number: "12", "123A"
    street: str | None = None        # "Marina View"
    building: str | None = None      # "Asia Square Tower 1"
    floor: str | None = None         # "08"
    unit: str | None = None          # "33"
    postal_code: str | None = None   # when the answer included it

    @property
    def line(self) -> str:
        """"12 Marina View, Asia Square Tower 1, #08-33" (the postal code is its own field)."""
        place = " ".join(part for part in (self.block_no, self.street) if part)
        # a unit without a floor is "Unit 45" ("#45" reads as floor 45)
        unit = f"#{self.floor}-{self.unit}" if self.floor and self.unit else (
            f"#{self.floor}" if self.floor else (f"Unit {self.unit}" if self.unit else ""))
        return ", ".join(part for part in (place, self.building, unit) if part)


ADDRESS_EXAMPLE = "for example: 12 Marina View, Asia Square Tower 1, #08-33"
# a short reason, then the parts as a small form (no long sentence, no repeated example).
# The answer may come back in the same layout, with or without the labels (``split_address`` reads both).
# a simpler form, no separate street line
ADDRESS_FORMAT = ("Please send the full address, for example:\n"
                  "• Block / house no. and street: 12 Marina View\n"
                  "• Building, floor, unit (optional): Asia Square Tower 1, #08-33")
ADDRESS_INCOMPLETE = f"That address looks incomplete. {ADDRESS_FORMAT}"
# our own example sent back as the address (seen in a WhatsApp run) is refused
EXAMPLE_ADDRESS = "That's our example address. Please send your own address."
# kept for callers: every refusal is now the one message
ADDRESS_NEEDS_BLOCK = ADDRESS_NEEDS_STREET = ADDRESS_NOT_REAL = ADDRESS_INCOMPLETE
# Not an address: placeholders and stand-ins ("xyz", "test", "my office")
NOT_AN_ADDRESS = frozenset({"xyz", "abc", "abcd", "asdf", "qwerty", "test", "testing", "sample", "dummy", "address",
                            "street", "road", "na", "n a", "none", "nil", "unknown", "home", "my home", "house",
                            "my house", "office", "my office", "same", "singapore", "same place", "same address",
                            "tbc", "tba", "later"})
# a place described, not an address ("near Bugis MRT"), or an address to come ("will send later")
_VAGUE = re.compile(r"^\s*(?:near|nearby|opposite|opp|beside|next\s+to|around|behind|in\s+front\s+of|at\s+the)\b"
                    r"|\b(?:to\s+be\s+(?:confirmed|advised)|will\s+(?:send|confirm|share|update)|later|t\.?b\.?[ca]\.?)\b",
                    re.IGNORECASE)
_BUILDING_WORDS = re.compile(r"\b(?:tower|towers|building|bldg|centre|center|plaza|mall|point|complex|house|hub|"
                             r"court|residences?|condo(?:minium)?|apartments?|suites?|square|place|park|city|"
                             r"hotel|school|campus|hall|block [a-z])\b", re.IGNORECASE)
_STREET_WORDS = re.compile(r"\b(?:road|rd|street|st|avenue|ave|drive|dr|lane|ln|way|crescent|cres|close|view|"
                           r"boulevard|blvd|walk|link|central|rise|terrace|hill|quay|circle|grove|loop|jalan|jln|"
                           r"lorong|lor|bukit|kampong|green|vale|heights|gardens?|north|south|east|west)\b",
                           re.IGNORECASE)
# "S521123" (S before the code, as on Singapore mail) is the postal code too
_POSTAL = re.compile(r"(?:singapore\s*)?(?:\bS|\b)(\d{6})\b", re.IGNORECASE)
_UNIT = re.compile(r"#\s*(\d{1,3})\s*-\s*([0-9a-z/]{1,10})|#\s*(\d{1,3})\b|\b(?:level|floor|lvl|fl)\s*(\d{1,3})"
                   r"(?:\s*,?\s*(?:unit|#)\s*([0-9a-z/-]{1,10}))?|\bunit\s*([0-9a-z/-]{1,10})", re.IGNORECASE)
_BLOCK = re.compile(r"^\s*(?:(?:blk|block|no\.?|number)\s*)?(\d{1,5}[a-z]?)\b\s*", re.IGNORECASE)


_PART_LABEL = re.compile(
    r"^\s*[•*\-–]?\s*(?:(block\s*/\s*house\s*no\.?|block\s*(?:no\.?)?|house\s*no\.?)|(street(?:\s*name)?|block\s*/\s*house\s*no\.?\s*and\s*street)"
    r"|(building(?:\s*,?\s*floor\s*,?\s*(?:and\s*)?unit)?(?:\s*\(optional\))?)|(floor|level)|(unit)"
    r"|(postal\s*code))\s*:\s*", re.IGNORECASE)
_BULLET = re.compile(r"^\s*[•*\-–]\s*")


def _from_form_layout(text: str) -> str:
    """an address sent in the layout the agent asked for ("• Block / house no.: 12" one part per line) as one
    line ("12 Marina View, Asia Square Tower 1, #08-33"); any other text is unchanged."""
    lines = [line for line in str(text or "").splitlines() if line.strip()]
    if len(lines) < 2:
        return str(text or "")
    parts: list[str] = []
    block = ""
    for line in lines:
        match = _PART_LABEL.match(line)
        value = (line[match.end():] if match else _BULLET.sub("", line)).strip(" ,")
        if not value:
            continue
        if match and match.group(1):
            block = value
        elif match and match.group(2):
            parts.append(f"{block} {value}".strip())
            block = ""
        elif match and match.group(4):
            parts.append(f"level {value}")
        elif match and match.group(5):
            parts.append(f"unit {value}")
        else:
            parts.append(value)
    if block:
        parts.insert(0, block)
    return ", ".join(parts)


def split_address(text: str) -> AddressParts:
    """Read the parts of a Singapore address written in any common way. Nothing is invented: a part that is
    not in the text stays None."""
    rest = " ".join(_from_form_layout(text).split())
    postal = _POSTAL.search(rest)
    rest = _POSTAL.sub(" ", rest) if postal else rest
    floor = unit = None
    match = _UNIT.search(rest)
    if match:
        floor = match.group(1) or match.group(3) or match.group(4)
        unit = match.group(2) or match.group(5) or match.group(6)
        rest = rest[:match.start()] + " " + rest[match.end():]
    rest = re.sub(r"\bsingapore\b", " ", rest, flags=re.IGNORECASE)
    segments = [s.strip(" .") for s in re.split(r"[,\n;]+", rest) if s.strip(" .")]
    block = street = building = None
    for segment in segments:
        found = _BLOCK.match(segment)
        if found and block is None:
            block, segment = found.group(1).upper(), segment[found.end():].strip(" .")
        if not segment:
            continue
        if _BUILDING_WORDS.search(segment) and not _STREET_WORDS.search(segment) and building is None:
            building = segment
        elif street is None:
            street = segment
        elif building is None:
            building = segment
    if street is None and building and block:  # "1 Raffles Place": a numbered place is the street
        street, building = building, None
    return AddressParts(block_no=block, street=street, building=building,
                        floor=floor.zfill(2) if floor else None, unit=unit.upper() if unit else None,
                        postal_code=postal.group(1) if postal else None)


def _real(text: str | None) -> bool:
    """A real name: at least 3 letters once words like "street" or "tower" are left out, and not a stand-in
    ("abc street", "xyz tower" are not)."""
    name = _BUILDING_WORDS.sub(" ", _STREET_WORDS.sub(" ", str(text or "").lower()))
    words = re.sub(r"[^a-z ]", " ", name).split()
    return sum(len(word) for word in words) >= 3 and " ".join(words) not in NOT_AN_ADDRESS


def _words(text: str) -> set[str]:
    """The words of an address to compare, numbers without leading zeros ("level 8" is "#08-…")."""
    words = {w.lstrip("0") or "0" if w.isdigit() else w for w in re.findall(r"[a-z0-9]+", text.lower())}
    return words - {"singapore", "blk", "block", "no", "unit", "level", "lvl", "floor", "fl"}


_EXAMPLE_WORDS = {"12", "marina", "view", "asia", "square", "tower", "1", "8", "33"}


def _is_our_example(text: str) -> bool:
    """the example in our questions ("12 Marina View, Asia Square Tower 1, #08-33" or "12 Marina View,
    #08-33"), whatever the layout. The same street with another unit is a real address and is accepted."""
    words = _words(_from_form_layout(text))
    return {"12", "marina", "view", "8", "33"} <= words <= _EXAMPLE_WORDS


def validate_street_address(value: str) -> ValidationResult:
    """a billing or delivery address. Accepted when it looks real: at
    least one number (block, house, building or unit) and a real name (not a stand-in such as "xyz", "my office"),
    and it is not a place described ("near Bugis MRT") or an address to come ("TBC"). No part is required on its
    own. Saved as ``AddressParts.line`` when the parts keep every word, else as typed (on one line)."""
    text = " ".join(_from_form_layout(str(value or "")).split()).strip(" ,.")
    if len(text) > 300:
        return rejected("Please provide a shorter address.")
    without_postal = _POSTAL.sub(" ", text)
    if (not re.search(r"\d", without_postal) or not _real(without_postal) or _VAGUE.search(text)
            or " ".join(re.sub(r"[^a-z ]", " ", text.lower()).split()) in NOT_AN_ADDRESS):
        return rejected(ADDRESS_INCOMPLETE)
    if _is_our_example(without_postal):
        return rejected(EXAMPLE_ADDRESS)
    line = split_address(text).line
    return accepted(line if line and _words(without_postal) <= _words(line) else without_postal.strip(" ,"))


def validate_address(value: str) -> ValidationResult:
    """The delivery address (free text, unchanged for now)."""
    return validate_optional_text(value, "billing or delivery address", 300)


# ------------------------------------------------------------------------------- postal code lookup
# at the address question a postal code alone is looked up (OneMap), the customer
# confirms the building, then gives the floor and unit; a location shared on WhatsApp is looked up the same way.
_POSTAL_ONLY = re.compile(r"^\s*(?:(?:it'?s|its|my|the|our)\s+)*(?:postal\s*code|post\s*code|postcode|zip(?:\s*code)?)?"
                          r"\s*(?:is|:)?\s*(?:singapore|sg|s)?\s*\(?\s*(\d{6})\s*\)?\s*[.!]?\s*$", re.IGNORECASE)
_BARE_UNIT = re.compile(r"^\s*(\d{1,3})\s*-\s*([0-9a-z]{1,6})\s*$", re.IGNORECASE)
_PLAIN_UNIT = re.compile(r"^\s*(\d{1,4}[a-z]?)\s*$", re.IGNORECASE)  # "34" -> "Unit 34"
_UNIT_FILLER = {"it", "its", "it's", "is", "the", "my", "on", "at", "unit", "floor", "level", "lvl", "fl", "number",
                "no", "and", "please"}
# UNIT-W: a floor and/or unit said in words, as on a voice call ("the floor number is 6 and the
# unit number is 48", "unit no 48"). Filler words between the keyword and the digits ("number", "no", "is", "the")
# are skipped, and the value must start with a digit, so the word "number" is never taken as the unit (was "Unit NUMBER").
_UNIT_FILLER_RUN = r"(?:\s+(?:number|no\.?|is|the))*\s*"
_WORDED_FLOOR_UNIT = re.compile(
    r"\b(?:floor|level|lvl|fl)\b" + _UNIT_FILLER_RUN + r"(\d{1,3})\b.*?\bunit\b" + _UNIT_FILLER_RUN
    + r"(\d{1,4}[a-z]?)\b", re.IGNORECASE)
_WORDED_UNIT = re.compile(r"\bunit\b" + _UNIT_FILLER_RUN + r"(\d{1,4}[a-z]?)\b", re.IGNORECASE)
NO_UNIT = "No unit"
_NO_UNIT = re.compile(r"^\s*(?:no\s*unit(?:\s*number)?|none|no|nil|n/?a|skip|landed(?:\s*(?:house|property))?|"
                      r"(?:it'?s\s+)?(?:a\s+)?(?:house|bungalow|terrace)|no\s*(?:floor|level)|not\s+applicable)"
                      r"[\s.!]*$", re.IGNORECASE)
# a WhatsApp location as the agent reads it (channels/whatsapp/client.location_text)
LOCATION_PREFIX = "Shared location:"
_LOCATION = re.compile(r"^Shared location:\s*(-?\d{1,2}(?:\.\d+)?),\s*(-?\d{1,3}(?:\.\d+)?)(?:\s*\|\s*(.*))?$",
                       re.DOTALL)


# orders are taken in Singapore only; a shared pin outside this box, or a 4- or 5-digit
# postal code (Singapore's have 6), is answered with that instead of a lookup
SINGAPORE_BOX = (1.13, 1.48, 103.59, 104.13)  # south, north, west, east (the main island and its islands)
_SHORT_POSTAL = re.compile(r"^\s*(?:(?:it'?s|its|my|the|our)\s+)*(?:postal\s*code|post\s*code|postcode|zip(?:\s*code)?)?"
                           r"\s*(?:is|:)?\s*(\d{4,5})\s*[.!]?\s*$", re.IGNORECASE)


def in_singapore(latitude: float, longitude: float) -> bool:
    south, north, west, east = SINGAPORE_BOX
    return south <= latitude <= north and west <= longitude <= east


def short_postal(value: str) -> str | None:
    """"53700", "postal code 1234": a postal code too short for Singapore; None for anything else."""
    found = _SHORT_POSTAL.match(value or "")
    return found.group(1) if found else None


def postal_only(value: str) -> str | None:
    """"238801", "S238801", "Singapore 238801", "my postal code is 238801": the postal code; None for anything else
    (an address with a street, two numbers)."""
    found = _POSTAL_ONLY.match(value or "")
    return found.group(1) if found else None


def _only_the_unit(text: str, match: re.Match[str]) -> bool:
    """The answer is just this floor/unit, not one buried in a longer address (at most one non-filler word around it)."""
    rest = re.sub(r"[^a-z' ]", " ", (text[:match.start()] + " " + text[match.end():]).lower()).split()
    return len([word for word in rest if word not in _UNIT_FILLER]) <= 1


def unit_number(value: str) -> str | None:
    """"#05-12", "05-12", "level 5 unit 12", "unit 12A", "34" (Unit 34), "the floor number is 6 and the unit number is
    48" (#06-48): the floor and unit as the address shows them ("#05-12"); None when the answer isn't a unit (or has
    more than the unit in it)."""
    text = " ".join(str(value or "").split())
    bare = _BARE_UNIT.match(text)
    if bare:
        return f"#{bare.group(1).zfill(2)}-{bare.group(2).upper()}"
    plain = _PLAIN_UNIT.match(text)
    if plain:  # only the unit's number: kept as the customer gave it, never read as a floor
        return f"Unit {plain.group(1).upper()}"
    # UNIT-W: a floor and unit, or a unit, spoken in words ("the floor number is 6 and the unit number is 48"); checked
    # before _UNIT, which would otherwise take the word "number" as the unit value
    worded = _WORDED_FLOOR_UNIT.search(text)
    if worded and _only_the_unit(text, worded):
        return f"#{worded.group(1).zfill(2)}-{worded.group(2).upper()}"
    said = _WORDED_UNIT.search(text)
    if said and _only_the_unit(text, said):
        return f"Unit {said.group(1).upper()}"
    found = _UNIT.search(text)
    if not found:
        return None
    rest = re.sub(r"[^a-z' ]", " ", (text[:found.start()] + " " + text[found.end():]).lower()).split()
    if len([word for word in rest if word not in _UNIT_FILLER]) > 1:
        return None
    floor, unit, floor_only, level, level_unit, unit_only = found.groups()
    if floor:
        return f"#{floor.zfill(2)}-{unit.upper()}"
    if floor_only:
        return f"#{floor_only.zfill(2)}"
    if level:
        return f"#{level.zfill(2)}-{level_unit.upper()}" if level_unit else f"Level {level}"
    if unit_only and unit_only.lower() in _UNIT_FILLER:
        return None  # "unit number" with no digit: the keyword's filler word is not a unit value
    return f"Unit {unit_only.upper()}"


def no_unit(value: str) -> bool:
    """"No unit", "none", "landed", "it's a house": the address has no floor or unit."""
    return bool(_NO_UNIT.match(value or ""))


def location_text(latitude: float, longitude: float, place: str = "") -> str:
    """The text a shared location becomes ("Shared location: 1.3254,103.9005 | Kampong Ubi View, …")."""
    return f"{LOCATION_PREFIX} {latitude},{longitude}" + (f" | {place}" if place else "")


def shared_location(value: str) -> tuple[float, float, str] | None:
    """(latitude, longitude, the place's name and address as WhatsApp gave them) or None."""
    found = _LOCATION.match((value or "").strip())
    if not found:
        return None
    return float(found.group(1)), float(found.group(2)), (found.group(3) or "").strip()
