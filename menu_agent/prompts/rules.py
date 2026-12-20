"""The recommendation settings and values the prompts are filled with: one source of truth.

Edit a value here, and every prompt that states it changes with it (then bump that prompt's version). The
groups, points and windows below are an example configuration for a menu catalogue; adapt them to your own.

Rules that Python enforces on input (3 working days' notice, nothing after 19:30, minimum guests) are kept in
``domain/validators.py`` and ``domain/menu_choice.py``; the prompts do not repeat them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from ..domain import pricing, recommendation

BUSINESS_NAME = os.getenv("MENU_AGENT_BUSINESS_NAME", "").strip() or "our catering service"
CURRENCY = os.getenv("MENU_AGENT_CURRENCY", "").strip() or "SGD"
MAX_GROUP_PICKS = 3   # up to 3 groups
# every related menu is shown (no fixed number, no "show more"); nothing related -> up to this many
# closest alternatives. Without a model answer, the first NO_MODEL_MENUS menus that suit the guest count.
MAX_CLOSEST_MENUS = 3
NO_MODEL_MENUS = 5


@dataclass(frozen=True)
class OccasionKind:
    name: str
    words: tuple[str, ...]          # words in the occasion or the customer's preferences that mean this kind
    group_points: dict[str, int]    # points each menu group gets for this kind
    note: str = ""


# Menu group rules. CORPORATE ("entry") is never recommended, so it has
# no points (Python also leaves it out of the groups offered).
OCCASION_KINDS: tuple[OccasionKind, ...] = (
    # birthday, kids, baby and gatherings are one kind
    OccasionKind("celebration", ("birthday", "anniversary", "party", "kids", "full month", "100 days", "baby",
                                 "family", "reunion", "friends", "farewell", "gathering"),
                 {"CELEBRATION": 3, "BUFFET": 2, "MINI_TAKEAWAY": 2, "LIVE_STATION": 1, "HIGH_TEA": 1},
                 note="CELEBRATION only for a birthday, a kids' party or a baby's full month or 100 days (its menus "
                      "are made for those); a family gathering, reunion or farewell gets BANQUET 1 instead"),
    OccasionKind("wedding", ("wedding", "marriage", "solemnisation", "reception", "engagement", "nikah", "bridal"),
                 {"WEDDING": 3, "BANQUET": 3, "BUFFET": 1, "LIVE_STATION": 1, "COCKTAIL": 1}),
    # corporate splits into buffet and bento / packed meal (CORPORATE_STYLES); these
    # points are for a corporate order whose style is not known yet (both styles offered)
    OccasionKind("corporate", ("meeting", "seminar", "conference", "training", "workshop", "office", "townhall",
                               "briefing", "company", "staff", "team", "launch"),
                 {"BUFFET": 2, "BENTO": 2, "PACKED_MEAL": 2, "PREMIUM": 1, "CORPORATE": 1},
                 note="also when contact_type is COMPANY and no other kind applies"),
    OccasionKind("festive", ("christmas", "new year", "chinese new year", "cny", "hari raya", "deepavali",
                             "thanksgiving"),
                 {"FESTIVE": 3, "FESTIVE_TKY": 2, "BUFFET": 1}),
    # no menus for it in the example catalogue, so no points
    OccasionKind("memorial", ("funeral", "wake", "memorial", "prayers"), {},
                 note="no menus for it yet"),
)
# one main occasion; when several apply, the first in this order wins
OCCASION_PRIORITY = recommendation.OCCASION_PRIORITY
# a meal said in the order's words stands for this eating window while the eating time is not known
MEAL_WINDOWS = {"breakfast": "up to 10:30", "lunch": "11:00-13:00", "tea": "13:30-15:00", "dinner": "from 17:00"}


@dataclass(frozen=True)
class CorporateStyle:
    name: str                       # the value of corporate_style in the prompts' <customer>
    words: tuple[str, ...]          # words that choose this style (the customer's answer or their order details)
    group_points: dict[str, int]    # replaces the corporate points when this style is chosen
    menus: str                      # the menu rule for this style


# "Buffet - buffet, premium, seminar; Corporate bento / packed meal - bento, rice
# bowl, packed meal". Seminar menus are in the CORPORATE group, rice bowls in the BENTO group.
CORPORATE_STYLES: tuple[CorporateStyle, ...] = (
    CorporateStyle("buffet", ("buffet", "premium", "seminar", "spread"),
                   {"BUFFET": 3, "PREMIUM": 3, "CORPORATE": 3},
                   "seminar menus first (SEMINAR, SEM, MORNING BREAK, AFTERNOON BREAK, LUNCH), then buffets and "
                   "premium buffets (BUFFET, PREMIUM, SPREAD)"),
    CorporateStyle("bento", ("bento", "packed meal", "packed", "rice bowl", "bowl", "lunch box", "meal box", "boxed"),
                   {"BENTO": 3, "PACKED_MEAL": 3},
                   "bento and rice bowl menus first (BENTO, BOWL), then packed meals and meal sets"),
)


@dataclass(frozen=True)
class EatingWindow:
    label: str                      # as the prompts state it, both ends included
    group_points: dict[str, int]    # menu group rules
    suits: str                      # menu rules: which menus suit this time, judged from the menu names
    first: str | None = None        # HH:MM, None = from the morning
    last: str = ""


# Eating windows: up to 10:30 is breakfast and high tea, 11:00-13:00 lunch, 13:30-15:00 high tea, from 17:00
# buffet, premium and mini menus. Any other time, or no eating time, adds nothing. The menu side names the menu
# kinds for each window, the same way the group side names groups. Orders end at the latest time set in
# domain/validators.py.
EATING_WINDOWS: tuple[EatingWindow, ...] = (
    EatingWindow("up to 10:30", {"HIGH_TEA": 2, "CORPORATE": 2, "MINI_TAKEAWAY": 1},
                 "breakfast and morning menus first (BREAKFAST, MORNING), then high tea and tea-break menus "
                 "(HIGH TEA, TEA TIME, BREAK)", None, "10:30"),
    EatingWindow("11:00-13:00", {"BUFFET": 1, "BENTO": 1, "PACKED_MEAL": 1},
                 "lunch menus (LUNCH), buffets and spreads (BUFFET, SPREAD, FEAST), bento, bowls and meal sets",
                 "11:00", "13:00"),
    EatingWindow("13:30-15:00", {"HIGH_TEA": 2},
                 "high tea, tea-time and afternoon-break menus (HIGH TEA, TEA TIME, AFTERNOON, BREAK, LIGHT BITES)",
                 "13:30", "15:00"),
    EatingWindow("from 17:00", {"BUFFET": 1, "PREMIUM": 1, "MINI_TAKEAWAY": 1},
                 "buffets and spreads (BUFFET, SPREAD, FEAST), premium buffets (PREMIUM), mini buffets and feasts "
                 "(MINI BUFFET, MINI FEAST)", "17:00", "19:30"),
)


# An event in November to January leans festive.
FESTIVE_MONTHS = ("November", "December", "January")
FESTIVE_MONTH_POINTS = {"FESTIVE": 2, "FESTIVE_TKY": 1}


@dataclass(frozen=True)
class GuestBand:
    label: str
    most_guests: int                # this band applies up to this many guests (inclusive)
    group_points: dict[str, int]
    menus: str = ""                 # menu rule for this band, if any


# Up to 10 guests: takeaway groups +1. Fewer than 25 guests: mini buffet and mini high tea (both are menus
# of MINI_TAKEAWAY), +2.
GUEST_BANDS: tuple[GuestBand, ...] = (
    GuestBand("up to 10 guests", 10, {"BENTO": 1, "PACKED_MEAL": 1, "MINI_TAKEAWAY": 1, "FESTIVE_TKY": 1}),
    GuestBand("fewer than 25 guests", 24, {"MINI_TAKEAWAY": 2},
              menus="prefer mini buffet and mini high tea menus (names with MINI BUFFET, MINI FEAST or "
                    "MINI HIGH TEA)"),
)


@dataclass(frozen=True)
class NotAFactor:
    detail: str
    why: str


# What must NOT change a recommendation (stated so the model does not infer it).
NOT_FACTORS: tuple[NotAFactor, ...] = (
    NotAFactor("delivery or self-collect", "it has nothing to do with which menus suit an "
                                           "order"),
    NotAFactor("the customer's name, email or contact details", "personal details never affect a choice"),
)


@dataclass(frozen=True)
class OccasionMenuRule:
    kinds: str
    rule: str


# Owner one menu rule per occasion kind (the same kinds as the group rules), naming the menus that
# suit it, judged from the menu names (the words in brackets). Before: "mostly the budget" for most occasions.
OCCASION_MENU_RULES: tuple[OccasionMenuRule, ...] = (
    OccasionMenuRule("celebration", "a kids' party: kids party menus first (KIDS PARTY); a baby's full month or 100 days: "
                                    "those menus first (FULL MONTH, 100 DAYS); a family gathering, reunion or farewell: "
                                    "buffets, feasts and spreads first (BUFFET, MINI BUFFET, FEAST, SPREAD), then party "
                                    "sets; any other celebration: party and celebration menus first (PARTY, PARTY SET, "
                                    "CELEBRATION, CROWD FAVOURITE), then buffets and feasts"),
    OccasionMenuRule("wedding", "wedding menus first (WED, WEDDING), then banquet, buffet, high tea and cocktail menus"),
    OccasionMenuRule("corporate", "seminar and office menus first (SEMINAR, SEM, OFFICE, EXECUTIVE, DIRECTOR, "
                                  "PRESIDENT), then bento, bowls, meal sets and break menus (BREAK, TEA TIME). "
                                  + "; ".join(f'With corporate_style "{style.name}": {style.menus}'
                                              for style in CORPORATE_STYLES)),
    OccasionMenuRule("festive",
                     "menus made for that festival, judged from the menu names. If the group has none, set "
                     "festive_unavailable to true and pick the closest menus with \"closest_alternative\""),
    OccasionMenuRule("memorial", "no menus are made for it: no occasion preference"),
)


@dataclass(frozen=True)
class PackageRule:
    """Menus priced per set or package, not per guest (domain/pricing.py decides the same for the total)."""
    words: tuple[str, ...] = field(default_factory=lambda: tuple(word.title() for word in pricing.PACKAGE_WORDS
                                                                  if "_" not in word))
    price_from: str = field(default_factory=lambda: f"{pricing.PACKAGE_FROM:g}")


PACKAGES = PackageRule()

# No match -> the closest alternative first; the Sales team is offered after that.
# Seasonal and promotional menus (ranked first) are not configured yet.
