"""Singapore addresses from OneMap (Singapore Land Authority).

A postal code, or a location shared on WhatsApp, is turned into the building's address (block, street, building,
postal code); the customer confirms it and adds the floor and unit. API (https://www.onemap.gov.sg/apidocs/):

    POST /api/auth/post/getToken             {"email", "password"} -> {"access_token", "expiry_timestamp"}
    GET  /api/common/elastic/search          searchVal, returnGeom, getAddrDetails, pageNum   (token required)
    GET  /api/public/revgeocode              location=lat,lng, buffer (m), addressType=All     (token required)

The token lasts 3 days and does not renew itself: it is asked for with ``ONEMAP_EMAIL`` / ``ONEMAP_PASSWORD``
when first needed, kept in memory, asked for again an hour before it expires, and once more when OneMap refuses it
(401). Nobody renews it by hand. Only the postal code or the coordinates are sent; never a name, phone or order.
the web form's single address field may hold a full address without its postal code;
``search`` then sends the block and street as typed, without the floor and unit, to find the postal code.

Found postal codes are saved (``address_lookup`` table, its own SQLite file), so a postal code seen before is
answered without calling OneMap. When OneMap can't be reached, ``Unavailable`` is raised and the conversation
asks for the address as before (typed in parts).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ..domain.field_specs import address_lookup_on

logger = logging.getLogger(__name__)

BASE_URL = "https://www.onemap.gov.sg"
TOKEN_PATH = "/api/auth/post/getToken"
SEARCH_PATH = "/api/common/elastic/search"
REVERSE_PATH = "/api/public/revgeocode"
EMAIL_SETTING, PASSWORD_SETTING = "ONEMAP_EMAIL", "ONEMAP_PASSWORD"
# ADDRESS_LOOKUP_ENABLED="false" turns the lookup off without removing the credentials (field_specs.address_lookup_on)
TIMEOUT = 4.0           # the customer is waiting for the reply
RENEW_BEFORE = 3600     # seconds before the token's expiry
REVERSE_BUFFER = 100    # metres around a shared pin (OneMap allows up to 500)
CACHE_FILE = "address_lookups.db"
_POSTAL = re.compile(r"^\d{6}$")
_EMPTY = {"", "NIL", "NULL", "NONE"}
_SMALL_WORDS = {"of", "and", "the", "at", "by"}
_UNIT = re.compile(r"#\s*\w+\s*-\s*\w+|\b(?:unit|level|floor|lvl)\s*\w+", re.IGNORECASE)  # never sent
_ROAD_WORDS = {"avenue": "ave", "road": "rd", "street": "st", "drive": "dr", "crescent": "cres", "boulevard": "blvd",
               "central": "ctrl", "north": "nth", "south": "sth", "upper": "upp", "lorong": "lor", "jalan": "jln"}


def _plain(text: str) -> str:
    """For comparing a street typed with OneMap's ("Ubi Avenue 1" = "UBI AVE 1"): lower case, words only, the usual
    short forms."""
    words = re.sub(r"[^a-z0-9 ]", " ", str(text).lower()).split()
    return " ".join(_ROAD_WORDS.get(word, word) for word in words)


class Unavailable(Exception):
    """OneMap couldn't be asked (no token, network, rate limit, an unexpected answer)."""


@dataclass(frozen=True)
class Address:
    block: str
    road: str
    building: str
    postal: str
    latitude: float | None = None
    longitude: float | None = None

    @property
    def street(self) -> str:
        """"640 Rowell Road" (the block or house number and the street)."""
        return " ".join(part for part in (self.block, self.road) if part)

    @property
    def line(self) -> str:
        """"640 Rowell Road, Rowell Court": the address without the floor and unit."""
        return ", ".join(part for part in (self.street, self.building) if part)

    @property
    def label(self) -> str:
        """"640 Rowell Road, Rowell Court, Singapore 200640": as the customer is asked to confirm it."""
        return f"{self.line}, Singapore {self.postal}"

    def with_unit(self, unit: str | None) -> str:
        """The saved address: street, building, then the unit ("12 Marina View, Asia Square Tower 1, #08-33")."""
        return ", ".join(part for part in (self.street, self.building, unit or "") if part)


def _value(raw: object) -> str:
    text = " ".join(str(raw or "").split())
    return "" if text.upper() in _EMPTY else text


def _readable(text: str) -> str:
    """"UBI AVENUE 1" -> "Ubi Avenue 1", "ST. ANDREW'S" -> "St. Andrew's" (OneMap answers in capitals)."""
    words = []
    for index, word in enumerate(text.split()):
        lower = word.lower()
        words.append(lower if index and lower in _SMALL_WORDS else word[:1].upper() + word[1:].lower())
    return " ".join(words)


def _number(raw: object) -> float | None:
    try:
        return float(str(raw))
    except ValueError:
        return None


def _address(block: object, road: object, building: object, postal: object, lat: object = None,
             lng: object = None) -> Address | None:
    code = _value(postal)
    if not _POSTAL.match(code):
        return None
    return Address(block=_value(block).upper(), road=_readable(_value(road)), building=_readable(_value(building)),
                   postal=code, latitude=_number(lat), longitude=_number(lng))


def _metres(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Distance between two nearby points (enough to pick the nearest building)."""
    x = math.radians(lng2 - lng1) * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(x, math.radians(lat2 - lat1)) * 6_371_000


class OneMap:
    def __init__(self, email: str, password: str, cache_path: Path | None = None, *, http: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time, base_url: str = BASE_URL) -> None:
        self._email, self._password = email, password
        self.cache_path = cache_path
        self.http = http or httpx.Client(timeout=TIMEOUT)
        self.clock = clock
        self.base_url = base_url.rstrip("/")
        self._token: str | None = None
        self._expires = 0.0
        self._bearer = False  # the docs' samples send the token as it is; "Bearer <token>" if OneMap asks for it
        self._lock = threading.Lock()
        if cache_path is not None:
            self._init_cache()

    def __repr__(self) -> str:  # the credentials and the token are never shown
        return f"OneMap(base_url={self.base_url!r}, cache={'on' if self.cache_path else 'off'})"

    @classmethod
    def from_env(cls, data_dir: Path | None = None) -> OneMap | None:
        """The lookup when ``ONEMAP_EMAIL`` and ``ONEMAP_PASSWORD`` are set and ``ADDRESS_LOOKUP_ENABLED`` isn't
        "false"; None otherwise (the address is asked as before)."""
        if not lookup_on():
            return None
        return cls(os.environ[EMAIL_SETTING].strip(), os.environ[PASSWORD_SETTING].strip(),
                   data_dir / CACHE_FILE if data_dir else None)

    # -- the two lookups ------------------------------------------------------------------------------------------

    def postal(self, code: str) -> Address | None:
        """The building with this postal code; None when OneMap has none. Raises ``Unavailable``."""
        code = code.strip()
        if not _POSTAL.match(code):
            return None
        saved = self._saved(code)
        if saved is not None:
            return saved
        answer = self._get(SEARCH_PATH, {"searchVal": code, "returnGeom": "Y", "getAddrDetails": "Y", "pageNum": 1})
        for row in answer.get("results") or []:
            found = _address(row.get("BLK_NO"), row.get("ROAD_NAME"), row.get("BUILDING"), row.get("POSTAL"),
                             row.get("LATITUDE"), row.get("LONGITUDE"))
            if found is not None and found.postal == code:
                self._save(found)
                return found
        return None

    def location(self, latitude: float, longitude: float) -> Address | None:
        """The nearest building with a postal code within ``REVERSE_BUFFER`` metres of a shared pin; None when
        there is none. Raises ``Unavailable``."""
        answer = self._get(REVERSE_PATH, {"location": f"{latitude},{longitude}", "buffer": REVERSE_BUFFER,
                                          "addressType": "All"})
        found = [a for a in (_address(row.get("BLOCK"), row.get("ROAD"), row.get("BUILDINGNAME"),
                                      row.get("POSTALCODE"), row.get("LATITUDE"), row.get("LONGITUDE"))
                             for row in answer.get("GeocodeInfo") or []) if a is not None]
        if not found:
            return None
        nearest = min(found, key=lambda a: _metres(latitude, longitude, a.latitude, a.longitude)
                      if a.latitude is not None and a.longitude is not None else math.inf)
        self._save(nearest)
        return nearest

    def search(self, text: str) -> Address | None:
        """the one building a typed address names ("1 Raffles Place, #20-01" → 048616): OneMap's search for
        the address without its floor and unit; a result counts only when its block number and street are in the
        text. None when there is no such building or more than one postal code fits. Raises ``Unavailable``."""
        query = _UNIT.sub(" ", str(text or ""))
        query = " ".join(re.sub(r"\bsingapore\b", " ", query, flags=re.IGNORECASE).replace(",", " ").split())[:100]
        if len(query) < 5 or not re.search(r"[a-z]{3}", query, re.IGNORECASE):
            return None
        answer = self._get(SEARCH_PATH, {"searchVal": query, "returnGeom": "Y", "getAddrDetails": "Y", "pageNum": 1})
        words = f" {_plain(query)} "
        fits: dict[str, Address] = {}
        for row in answer.get("results") or []:
            found = _address(row.get("BLK_NO"), row.get("ROAD_NAME"), row.get("BUILDING"), row.get("POSTAL"),
                             row.get("LATITUDE"), row.get("LONGITUDE"))
            if found is None or not found.road or f" {_plain(found.road)} " not in words:
                continue
            if found.block and f" {_plain(found.block)} " not in words:
                continue
            fits.setdefault(found.postal, found)
        if len(fits) != 1:
            return None
        found = next(iter(fits.values()))
        self._save(found)
        return found

    # -- the token ------------------------------------------------------------------------------------------------

    def _current_token(self, *, renew: bool = False) -> str:
        with self._lock:
            if renew or not self._token or self._expires - self.clock() < RENEW_BEFORE:
                self._token, self._expires = self._new_token()
            return self._token

    def _new_token(self) -> tuple[str, float]:
        try:
            response = self.http.post(self.base_url + TOKEN_PATH, json={"email": self._email,
                                                                         "password": self._password})
        except httpx.HTTPError as error:
            raise Unavailable(f"token: {type(error).__name__}") from error
        if response.status_code != 200:
            raise Unavailable(f"token: HTTP {response.status_code}")
        try:
            body = response.json()
            token = str(body["access_token"])
            expires = float(body.get("expiry_timestamp") or self.clock() + 3 * 86400)
        except (ValueError, KeyError, TypeError) as error:
            raise Unavailable("token: unexpected answer") from error
        logger.info("onemap_token_renewed expires_in_hours=%.0f", (expires - self.clock()) / 3600)
        return token, expires

    def _get(self, path: str, params: dict) -> dict:
        """One GET with the token: a refused token (401) is renewed once; a request for a bearer token (400 saying
        so) is sent again with "Bearer "."""
        renew = False
        for _attempt in range(3):
            token = self._current_token(renew=renew)
            headers = {"Authorization": f"Bearer {token}" if self._bearer else token}
            try:
                response = self.http.get(self.base_url + path, params=params, headers=headers)
            except httpx.HTTPError as error:
                raise Unavailable(f"{path}: {type(error).__name__}") from error
            if response.status_code == 401 and not renew:
                renew = True
                continue
            if response.status_code == 400 and "bearer" in response.text.lower() and not self._bearer:
                self._bearer, renew = True, False
                continue
            if response.status_code != 200:
                raise Unavailable(f"{path}: HTTP {response.status_code}")
            try:
                body = response.json()
            except ValueError as error:
                raise Unavailable(f"{path}: not JSON") from error
            if not isinstance(body, dict):
                raise Unavailable(f"{path}: unexpected answer")
            return body
        raise Unavailable(f"{path}: token refused")

    # -- saved lookups ----------------------------------------------------------------------------------------------

    def _init_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(self.cache_path) as db:
                db.execute("CREATE TABLE IF NOT EXISTS address_lookup (postal_code TEXT PRIMARY KEY, "
                           "address_json TEXT NOT NULL, saved_at TEXT NOT NULL)")
        except (sqlite3.Error, OSError) as error:
            logger.warning("onemap_cache_off category=%s", type(error).__name__)
            self.cache_path = None

    def _saved(self, code: str) -> Address | None:
        if self.cache_path is None:
            return None
        try:
            with sqlite3.connect(self.cache_path) as db:
                row = db.execute("SELECT address_json FROM address_lookup WHERE postal_code = ?", (code,)).fetchone()
            return Address(**json.loads(row[0])) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def _save(self, address: Address) -> None:
        if self.cache_path is None:
            return
        try:
            with sqlite3.connect(self.cache_path) as db:
                db.execute("INSERT OR REPLACE INTO address_lookup (postal_code, address_json, saved_at) "
                           "VALUES (?, ?, ?)", (address.postal, json.dumps(asdict(address)),
                                                datetime.now(UTC).isoformat(timespec="seconds")))
        except sqlite3.Error as error:
            logger.warning("onemap_cache_not_saved category=%s", type(error).__name__)


def lookup_on() -> bool:
    """OneMap's email and password are set, and ``ADDRESS_LOOKUP_ENABLED`` isn't "false" (the same check
    the address questions use)."""
    return address_lookup_on()
