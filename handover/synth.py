"""Deterministic generator for a fictional acquired firm, "Harbor & Pine CPAs".

It writes two folders. `input/` is what an acquirer would actually receive:
legacy ledgers in three invented export layouts, legacy charts of accounts,
opening balances and bank statements. `truth/` is the answer key (the right
category for every bank line and the list of seeded problems). The pipeline
only ever reads `input/`; `truth/` exists so the evaluation can score it.

Nothing here models a real accounting product. The layouts are made up to
exercise the parser with different headers, dates and sign conventions.
"""

from __future__ import annotations

import calendar
import csv
import json
import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from .money import plain

YEAR = 2026
CHK, SAV, CARD = "chk", "sav", "card"
ACCT_CODE = {CHK: 1000, SAV: 1010, CARD: 2100}
SLUG = {CHK: "checking", SAV: "savings", CARD: "card"}
BEHIND_FROM_MONTH = 10
CITIES = ("ANN ARBOR", "YPSILANTI", "SALINE", "DEXTER", "CHELSEA", "PLYMOUTH")
CUSTOMERS = ("Alder", "Bishop", "Castillo", "Dunn", "Evers", "Fontaine", "Gray", "Haddad", "Iverson", "Joshi")

# Standard code -> the name each layout's bookkeeper habitually used (A, B, C).
LEGACY_NAMES: dict[int, tuple[str, str, str]] = {
    1000: ("Operating Account", "Checking", "Business Checking"),
    1010: ("Reserve Savings", "Savings", "Business Savings"),
    1100: ("Accounts Receivable", "A/R", "Customer Invoices"),
    1200: ("Inventory Asset", "Inventory", "Stock on Hand"),
    1500: ("Furniture & Equipment", "Equip", "Equipment"),
    1590: ("Accumulated Depreciation", "Accum Depr", "Accumulated Depreciation"),
    2100: ("Corporate Card", "Visa", "Business Credit Card"),
    2300: ("Sales Tax Payable", "Sales Tax", "Sales Tax"),
    2500: ("Note Payable - Bank", "Bank Loan", "Equipment Loan"),
    3000: ("Owner's Capital", "Capital", "Owner Investment"),
    3100: ("Owner's Draw", "Draws", "Owner Withdrawals"),
    3200: ("Retained Earnings", "RE", "Retained Earnings"),
    4000: ("Sales", "Sales", "Sales Income"),
    4100: ("Service Revenue", "Fees", "Service Income"),
    4910: ("Interest Income", "Int Inc", "Interest Earned"),
    5000: ("Cost of Goods Sold", "Materials", "Materials & Parts"),
    5100: ("Subcontractor Expense", "Subs", "Outside Services"),
    6000: ("Advertising & Promotion", "Ads", "Marketing"),
    6050: ("Merchant Account Fees", "CC Fees", "Card Processing"),
    6100: ("Bank Service Charges", "Bank Chgs", "Bank Fees"),
    6150: ("Dues & Subscriptions", "Dues/Subs", "Memberships"),
    6200: ("Automobile Expense", "Vehicle", "Car & Truck"),
    6250: ("Insurance Expense", "Ins", "Insurance"),
    6350: ("Professional Fees", "Acctg & Legal", "Accountant"),
    6400: ("Meals & Entertainment", "M&E", "Meals"),
    6450: ("Office Supplies", "Office", "Office Stuff"),
    6500: ("Salaries & Wages", "Wages", "Payroll"),
    6510: ("Payroll Tax Expense", "PR Taxes", "Payroll Taxes"),
    6550: ("Rent Expense", "Occupancy", "Rent"),
    6600: ("Repairs & Maintenance", "R&M", "Repairs"),
    6650: ("Shop Supplies", "Supplies", "Shop Supplies"),
    6700: ("Computer & Software", "Software", "Apps & Software"),
    6750: ("Telephone & Internet", "Telecom", "Phone & Internet"),
    6850: ("Utilities", "Utils", "Utilities"),
    6900: ("Licenses & Permits", "Tax & Lic", "Licenses"),
    6990: ("Miscellaneous", "Misc", "Other"),
    7000: ("Depreciation Expense", "Depr", "Depreciation"),
    9000: ("Ask My Accountant", "Suspense", "Uncategorized"),
}
STD_TYPE_BY_RANGE = ((2000, "asset"), (3000, "liability"), (4000, "equity"), (5000, "income"), (6000, "cogs"))
MISBOOK_CODES = (6450, 6650, 6600, 6990, 6150, 6400)


@dataclass(frozen=True)
class Vendor:
    """A payee the business pays repeatedly. `code` is a category or a {category: weight} mix."""

    payee: str
    bank: str
    code: int | tuple[tuple[int, float], ...]
    lo: int
    hi: int
    per_month: float
    acct: str = CARD


def _mix(**weights: float) -> tuple[tuple[int, float], ...]:
    """Build a category mix from keyword arguments like c6450=0.5."""
    return tuple((int(k[1:]), w) for k, w in weights.items())


COMMON_VENDORS: tuple[Vendor, ...] = (
    Vendor("DTE Energy", "DTE ENERGY", 6850, 180, 650, 1, CHK),
    Vendor("Comcast Business", "COMCAST BUSINESS", 6750, 120, 260, 1, CHK),
    Vendor("Hartland Mutual", "HARTLAND MUTUAL INS", 6250, 300, 900, 1, CHK),
    Vendor("Harbor & Pine CPAs", "HARBOR PINE CPAS", 6350, 350, 350, 1, CHK),
    Vendor("CardPoint fees", "CARDPOINT MERCH FEE", 6050, 60, 300, 1, CHK),
    Vendor("State of Michigan", "STATE OF MICHIGAN LARA", 6900, 25, 150, 0.15, CHK),
    Vendor("Verizon Wireless", "VERIZON WIRELESS", 6750, 90, 240, 1),
    Vendor("Google Workspace", "GOOGLE WORKSPACE", 6700, 36, 144, 1),
    Vendor("Staples", "STAPLES", 6450, 25, 220, 1),
    Vendor("Amazon", "AMAZON MKTPLACE", _mix(c6450=0.5, c6650=0.25, c3100=0.12, c1500=0.13), 15, 400, 2),
    Vendor("Shell", "SHELL OIL", 6200, 35, 95, 1.2),
    Vendor("Speedway", "SPEEDWAY", _mix(c6200=0.85, c6400=0.15), 20, 80, 1),
    Vendor("USPS", "USPS PO", 6450, 8, 60, 0.6),
    Vendor("Google Ads", "GOOGLE ADS", 6000, 100, 600, 1),
    Vendor("Blue Heron Cafe", "BLUE HERON CAFE", 6400, 18, 90, 0.5),
    Vendor("Lakeside Grill", "LAKESIDE GRILL", 6400, 25, 140, 0.5),
)
# Payees that only ever show up in activity nobody has booked yet.
NEVER_SEEN: tuple[tuple[str, int, int, int], ...] = (
    ("RIVERBEND SUPPLY", 6650, 60, 600),
    ("NORTHSIDE HARDWARE", 6650, 15, 180),
    ("KERRYTOWN CAFE", 6400, 12, 70),
    ("J MILLER CONSULTING", 6350, 400, 1500),
    ("TRI STATE SIGNS", 6000, 150, 900),
    ("ACME FIRE PROTECTION", 6600, 120, 480),
    ("LAKELAND TOWING", 6200, 90, 260),
    ("WOLVERINE UNIFORM", 6650, 40, 220),
)
PERSONAL: tuple[tuple[str, int, int], ...] = (
    ("NETFLIX.COM", 15, 23),
    ("SEPHORA", 30, 160),
    ("TICKETMASTER", 80, 320),
    ("PELOTON", 44, 44),
)


@dataclass(frozen=True)
class ClientSpec:
    """Everything that makes one fictional client different from the others."""

    id: str
    name: str
    industry: str
    sector: str
    layout: str
    income_code: int
    owner: str
    landlord: str
    costco: int
    vendors: tuple[Vendor, ...]
    checks: tuple[tuple[str, int], ...]
    batched: bool = False
    sales_tax: bool = False
    extras: tuple[tuple[str, int, tuple[str, ...]], ...] = ()
    renames: tuple[tuple[int, str], ...] = ()
    problems: frozenset[str] = frozenset({"missed", "miscat", "fees"})


_HANDY = (("R. Alvarez Handyman", 6600), ("Tom's Snow Removal", 6600), ("K. Brandt contract labor", 5100))
_GRAINGER = Vendor("Grainger", "GRAINGER", 6650, 30, 380, 1.2)
_HOME_DEPOT = Vendor("Home Depot", "THE HOME DEPOT", _mix(c5000=0.8, c6600=0.2), 40, 900, 4)
_FOODSERVICE = Vendor("Peninsula Foodservice", "PENINSULA FOODSERVICE", 5000, 300, 1800, 3, CHK)
_DAIRY = Vendor("Dairy Fresh", "DAIRY FRESH", 5000, 80, 420, 2, CHK)
_SHOPIFY = Vendor("Shopify", "SHOPIFY", 6700, 39, 105, 1)
_DEFAULT = frozenset({"missed", "miscat", "fees"})

CLIENTS: tuple[ClientSpec, ...] = (
    ClientSpec(
        "c01", "Kowalski Auto Repair", "auto repair shop", "trades", "A", 4100, "M KOWALSKI", "Packard Road Properties", 6450,
        (Vendor("NAPA Auto Parts", "NAPA AUTO PARTS", 5000, 80, 900, 4, CHK),
         Vendor("Great Lakes Parts Supply", "GREAT LAKES PARTS", 5000, 150, 1400, 3, CHK),
         Vendor("Snap-on Tools", "SNAP-ON TOOLS", _mix(c6650=0.7, c1500=0.3), 40, 700, 1),
         Vendor("Safety-Kleen", "SAFETY KLEEN", 6650, 90, 260, 1, CHK), _GRAINGER),
        _HANDY, renames=((6200, "Auto Exp"),), extras=(("General Expense", 6650, ("Grainger", "Safety-Kleen")),),
        problems=_DEFAULT | {"dupes"},
    ),
    ClientSpec(
        "c02", "Maple Grove Dental", "dental practice", "professional", "B", 4100, "DR S PATEL", "Maple Grove Realty", 6450,
        (Vendor("Midwest Dental Supply", "MIDWEST DENTAL SUPPLY", 5000, 200, 1600, 4, CHK),
         Vendor("Lakeshore Dental Lab", "LAKESHORE DENTAL LAB", 5100, 300, 1900, 3, CHK),
         Vendor("ClearPath Sterilization", "CLEARPATH STERILIZATION", 6650, 60, 240, 1)),
        _HANDY[:2], batched=True, problems=frozenset({"clean"}),
    ),
    ClientSpec(
        "c03", "Third Street Bakery", "bakery", "food", "C", 4000, "L NGUYEN", "Third Street Properties", 5000,
        (Vendor("Great Lakes Flour Co", "GREAT LAKES FLOUR", 5000, 200, 1100, 4, CHK),
         _FOODSERVICE, _DAIRY,
         Vendor("Eastern Market Produce", "EASTERN MARKET PRODUCE", 5000, 40, 300, 2)),
        _HANDY[:2], sales_tax=True, problems=_DEFAULT | {"personal"},
    ),
    ClientSpec(
        "c04", "Bergstrom Builders", "general contractor", "trades", "A", 4100, "E BERGSTROM", "Jackson Ave Properties", 6450,
        (_HOME_DEPOT, Vendor("Huron Valley Lumber", "HURON VALLEY LUMBER", 5000, 200, 3200, 3, CHK),
         Vendor("Tri-County Equipment Rental", "TRI COUNTY EQUIP RENTAL", 6650, 120, 900, 1.5), _GRAINGER),
        (("D. Okafor Drywall", 5100), ("Reyes Electric", 5100), ("P. Lind Painting", 5100), ("R. Alvarez Handyman", 6600)),
        batched=True, problems=_DEFAULT | {"dupes", "one_sided"},
    ),
    ClientSpec(
        "c05", "Indigo Thread Studio", "textile studio", "retail_making", "B", 4000, "A ROSSI", "Liberty Lofts Realty", 6450,
        (Vendor("Wool & Dye Supply", "WOOL AND DYE SUPPLY", 5000, 80, 900, 3),
         Vendor("Fabric Depot", "FABRIC DEPOT", 5000, 40, 600, 3),
         Vendor("Etsy seller fees", "ETSY SELLER FEES", 6050, 20, 180, 1, CHK), _SHOPIFY),
        _HANDY[:2], sales_tax=True,
    ),
    ClientSpec(
        "c06", "Saline Precision Machining", "small manufacturer", "retail_making", "C", 4000, "G HOFFMAN", "Industrial Park Properties", 6650,
        (Vendor("Motor City Steel", "MOTOR CITY STEEL", 5000, 400, 5200, 4, CHK),
         Vendor("Fastenal", "FASTENAL", _mix(c6650=0.6, c5000=0.4), 30, 500, 3), _GRAINGER,
         Vendor("Precision Coatings", "PRECISION COATINGS", 5100, 300, 2400, 2, CHK)),
        _HANDY, problems=_DEFAULT | {"opening"},
    ),
    ClientSpec(
        "c07", "Casa Lupita", "restaurant", "food", "A", 4000, "R ORTEGA", "Main Street Realty", 5000,
        (_FOODSERVICE, _DAIRY,
         Vendor("Great Lakes Wine & Spirits", "GREAT LAKES WINE SPIRITS", 5000, 200, 1500, 3, CHK),
         Vendor("CleanLine Sanitation", "CLEANLINE SANITATION", 6650, 60, 220, 1, CHK),
         Vendor("Spotify", "SPOTIFY", 6150, 12, 12, 1)),
        _HANDY[:2], sales_tax=True,
    ),
    ClientSpec(
        "c08", "Greenway Lawn & Landscape", "landscaping", "trades", "B", 4100, "T WASHINGTON", "Carpenter Road Properties", 6450,
        (Vendor("Greenway Landscape Supply", "GREENWAY LANDSCAPE SUPPLY", 5000, 100, 1800, 4, CHK),
         Vendor("Home Depot", "THE HOME DEPOT", _mix(c5000=0.6, c6650=0.4), 30, 500, 3),
         Vendor("NAPA Auto Parts", "NAPA AUTO PARTS", 6200, 20, 300, 1.5),
         Vendor("Huron Power Equipment", "HURON POWER EQUIPMENT", _mix(c6600=0.7, c1500=0.3), 60, 1400, 1.2),
         Vendor("Marathon", "MARATHON PETRO", 6200, 40, 140, 3)),
        _HANDY, problems=_DEFAULT | {"behind"},
    ),
    ClientSpec(
        "c09", "Whitfield Law Office", "law office", "professional", "C", 4100, "J WHITFIELD", "Courthouse Square Properties", 6400,
        (Vendor("Lexway Research", "LEXWAY RESEARCH", 6150, 180, 420, 1),
         Vendor("Washtenaw County Clerk", "WASHTENAW CO CLERK", 6900, 20, 260, 2),
         Vendor("State Bar of Michigan", "STATE BAR OF MICHIGAN", 6150, 300, 400, 0.1),
         Vendor("Courier Express", "COURIER EXPRESS", 6450, 15, 80, 1.5)),
        _HANDY[:2], batched=True, problems=frozenset({"clean"}),
    ),
    ClientSpec(
        "c10", "Huron Valley Veterinary", "veterinary clinic", "professional", "A", 4100, "DR K ANDERSEN", "Zeeb Road Properties", 6450,
        (Vendor("Midwest Veterinary Supply", "MIDWEST VETERINARY SUPPLY", 5000, 200, 1900, 4, CHK),
         Vendor("Great Lakes Animal Lab", "GREAT LAKES ANIMAL LAB", 5100, 150, 1100, 3, CHK),
         Vendor("PetMed Wholesale", "PETMED WHOLESALE", 5000, 100, 900, 2),
         Vendor("BioWaste Solutions", "BIOWASTE SOLUTIONS", 6650, 80, 200, 1, CHK)),
        _HANDY[:2], batched=True, problems=_DEFAULT | {"personal"},
    ),
    ClientSpec(
        "c11", "Mighty Good Roasters", "coffee roaster", "food", "B", 4000, "C BAKER", "Depot Street Realty", 6650,
        (Vendor("Origin Green Coffee Imports", "ORIGIN GREEN COFFEE", 5000, 600, 4200, 2, CHK),
         Vendor("Uline", "ULINE", 6650, 60, 500, 1.5), _DAIRY, _SHOPIFY),
        _HANDY[:2], sales_tax=True, extras=(("Fuel", 6200, ("Shell", "Speedway")),),
        problems=_DEFAULT | {"one_sided"},
    ),
    ClientSpec(
        "c12", "Wheelhouse Bikes", "bike shop", "retail_making", "C", 4000, "N FISCHER", "Stadium Blvd Properties", 6450,
        (Vendor("Quality Cycle Parts", "QUALITY CYCLE PARTS", 5000, 200, 2600, 4, CHK),
         Vendor("Northern Bicycle Co", "NORTHERN BICYCLE CO", 5000, 800, 6000, 1.5, CHK),
         Vendor("Blue Tool Co", "BLUE TOOL CO", 6650, 30, 300, 1), _SHOPIFY),
        _HANDY[:2], sales_tax=True, problems=_DEFAULT | {"dupes"},
    ),
)


@dataclass
class Event:
    """One real-world money movement, as the bank saw it and as the bookkeeper booked it."""

    day: date
    acct: str
    amount: int
    bank_desc: str
    payee: str
    code: int
    other: str | None = None
    other_desc: str = ""
    recorded: bool = True
    booked: int | None = None
    ledger_day: date | None = None
    parts: tuple[tuple[str, int], ...] = ()
    dup: bool = False
    check_no: str = ""
    tags: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class LegacyAccount:
    """One account in a client's legacy chart, with the standard code it truly corresponds to."""

    code: int
    name: str
    number: str
    legacy_type: str
    ref: str
    label: str


def std_type(code: int) -> str:
    """Type of a standard account, from the standard chart's numbering."""
    for limit, kind in STD_TYPE_BY_RANGE:
        if code < limit:
            return kind
    return "expense"


def _legacy_type(layout: str, code: int) -> str:
    """How each invented layout labels an account's type. B and C are deliberately coarse."""
    kind = std_type(code)
    if layout == "A":
        return {"asset": "Asset", "liability": "Liability", "equity": "Equity", "income": "Revenue",
                "cogs": "Cost of Sales", "expense": "Expense"}[kind]
    if code in (1000, 1010):
        return "BANK" if layout == "B" else "Bank"
    if code == 2100:
        return "CCARD" if layout == "B" else "Credit Card"
    if layout == "B":
        if kind == "asset":
            return "FA" if code >= 1500 else "OCA"
        if kind == "liability":
            return "LTL" if code == 2500 else "OCL"
        return {"equity": "EQ", "income": "INC", "cogs": "EXP", "expense": "EXP"}[kind]
    return {"asset": "Asset", "liability": "Liability", "equity": "Equity", "income": "Income",
            "cogs": "Expense", "expense": "Expense"}[kind]


class Chart:
    """A client's legacy chart of accounts and the rule for which account a booking lands in."""

    def __init__(self, spec: ClientSpec, codes: set[int]) -> None:
        column = "ABC".index(spec.layout)
        renames = dict(spec.renames)
        wanted = [(code, renames.get(code, LEGACY_NAMES[code][column]), ()) for code in sorted(codes)]
        wanted += [(code, name, payees) for name, code, payees in spec.extras]
        wanted.sort(key=lambda item: (item[0], item[1]))
        counters: dict[str, int] = {}
        self.accounts: list[LegacyAccount] = []
        self._main: dict[int, LegacyAccount] = {}
        self._by_payee: dict[tuple[int, str], LegacyAccount] = {}
        for code, name, payees in wanted:
            account = self._make(spec.layout, code, name, counters)
            self.accounts.append(account)
            if payees:
                for payee in payees:
                    self._by_payee[(code, payee)] = account
            else:
                self._main[code] = account

    @staticmethod
    def _make(layout: str, code: int, name: str, counters: dict[str, int]) -> LegacyAccount:
        kind = std_type(code)
        counters[kind] = counters.get(kind, 0) + 1
        base = ["asset", "liability", "equity", "income", "cogs", "expense"].index(kind) + 1
        if layout == "A":
            number = str(base * 1000 + counters[kind] * 10)
            return LegacyAccount(code, name, number, _legacy_type(layout, code), number, name)
        if layout == "B":
            number = str(base * 100 + counters[kind])
            return LegacyAccount(code, name, number, _legacy_type(layout, code), number, f"{number} · {name}")
        return LegacyAccount(code, name, "", _legacy_type(layout, code), name, name)

    def pick(self, code: int, payee: str = "") -> LegacyAccount:
        """The legacy account the old bookkeeper used for this category and payee."""
        return self._by_payee.get((code, payee)) or self._main[code]


def _pick_code(rng: random.Random, code: int | tuple[tuple[int, float], ...]) -> int:
    """Resolve a vendor's category, drawing from its mix when the payee is genuinely ambiguous."""
    if isinstance(code, int):
        return code
    return rng.choices([c for c, _ in code], weights=[w for _, w in code])[0]


def _descriptor(rng: random.Random, name: str, acct: str, day: date) -> str:
    """Dress a merchant name the way bank statements do: prefixes, store numbers, cities, card digits."""
    if acct == CARD:
        text = rng.choice(("", "", "POS PURCHASE ", "RECURRING PAYMENT ")) + name
        roll = rng.random()
        if roll < 0.55:
            text += f" #{rng.randint(100, 9999):04d}"
            if rng.random() < 0.6:
                text += f" {rng.choice(CITIES)} MI"
        elif roll < 0.70:
            text += f" {rng.choice(CITIES)} MI"
        if rng.random() < 0.25:
            text += " CARD 4821"
        if rng.random() < 0.15:
            text += day.strftime(" %m/%d")
        return text
    text = rng.choice(("ACH DEBIT ", "ACH DEBIT ", "", "POS DEBIT ")) + name
    if rng.random() < 0.3:
        text += f" WEB ID {rng.randint(10000, 99999)}"
    return text


def _month_end(month: int) -> int:
    return calendar.monthrange(YEAR, month)[1]


def _paydays() -> list[date]:
    """Every other Friday of the year, starting January 9."""
    day, out = date(YEAR, 1, 9), []
    while day.year == YEAR:
        out.append(day)
        day += timedelta(days=14)
    return out


def _split(rng: random.Random, total: int, parts: int) -> list[int]:
    """Split a total into uneven positive parts that sum exactly to it."""
    weights = [rng.uniform(0.5, 1.5) for _ in range(parts)]
    amounts = [int(total * w / sum(weights)) for w in weights]
    amounts[-1] += total - sum(amounts)
    return amounts


class _Books:
    """Builds one client's year of events, then layers the seeded problems on top."""

    def __init__(self, spec: ClientSpec, rng: random.Random, opening_card: int) -> None:
        self.spec, self.rng, self.events = spec, rng, []
        self.opening_card = opening_card
        self.rent = rng.randint(18, 60) * 10000
        self.loan = rng.randint(40, 150) * 1000
        self.wages = rng.randint(3000, 12000) * 100
        self.fee = rng.choice((1500, 2500, 3000))
        self.check_no = rng.randint(1001, 4000)

    def add(self, day: date, acct: str, amount: int, bank: str, payee: str, code: int, **extra: object) -> Event:
        """Record one event. Card purchases and checks are often booked a day or two before they clear."""
        event = Event(day, acct, amount, bank, payee, code, **extra)  # type: ignore[arg-type]
        lag = self.rng.choice((0, 0, 0, 1, 2)) if (acct == CARD or event.check_no) else 0
        event.ledger_day = max(date(YEAR, 1, 1), day - timedelta(days=lag))
        self.events.append(event)
        return event

    def _day(self, month: int) -> date:
        return date(YEAR, month, self.rng.randint(1, _month_end(month)))

    def build(self) -> list[Event]:
        """Generate the year month by month, then seed the problems."""
        for month in range(1, 13):
            self._vendors(month)
            self._fixed(month)
            self._transfers(month)
            self._income(month)
        self._problems()
        self.events.sort(key=lambda e: e.day)
        return self.events

    def _vendors(self, month: int) -> None:
        costco = Vendor("Costco Wholesale", "COSTCO WHSE", self.spec.costco, 60, 520, 1)
        for vendor in COMMON_VENDORS + self.spec.vendors + (costco,):
            count = int(vendor.per_month) + (self.rng.random() < vendor.per_month % 1)
            for _ in range(count):
                day = self._day(month)
                amount = -self.rng.randint(vendor.lo * 100, vendor.hi * 100)
                self.add(day, vendor.acct, amount, _descriptor(self.rng, vendor.bank, vendor.acct, day),
                         vendor.payee, _pick_code(self.rng, vendor.code))

    def _fixed(self, month: int) -> None:
        spec, rng = self.spec, self.rng
        self.add(date(YEAR, month, 1), CHK, -self.rent, f"ACH DEBIT {spec.landlord.upper()}", spec.landlord, 6550)
        self.add(date(YEAR, month, 15), CHK, -self.loan, "FIRST LAKES BANK LOAN PMT", "First Lakes Bank", 2500)
        for payday in (d for d in _paydays() if d.month == month):
            wages = int(self.wages * rng.uniform(0.95, 1.05))
            stamp = payday.strftime("%y%m%d")
            self.add(payday, CHK, -wages, f"PAYWELL PAYROLL {stamp}", "PayWell Payroll", 6500)
            self.add(payday, CHK, -int(wages * 0.22), f"PAYWELL TAX IMPOUND {stamp}", "PayWell Tax", 6510)
        self.add(date(YEAR, month, 28), CHK, -self.fee, "MONTHLY SERVICE FEE", "Bank service charge", 6100, tags={"fee"})
        for _ in range(1 + (rng.random() < 0.5)):
            self.add(self._day(month), CHK, -rng.randint(15, 60) * 10000, f"ONLINE TRANSFER TO {spec.owner}",
                     "Owner draw", 3100)
        for _ in range(1 + (rng.random() < 0.5)):
            payee, code = rng.choice(spec.checks)
            self.check_no += 1
            self.add(self._day(month), CHK, -rng.randint(150, 2400) * 100, f"CHECK {self.check_no}", payee, code,
                     check_no=str(self.check_no))
        if spec.sales_tax:
            self.add(date(YEAR, month, 20), CHK, -rng.randint(400, 2200) * 100, "MI DEPT OF TREASURY SALES TAX",
                     "Michigan Treasury", 2300)

    def _transfers(self, month: int) -> None:
        rng = self.rng
        if month == 1:
            owed = self.opening_card
        else:
            owed = -sum(e.amount for e in self.events if e.acct == CARD and e.day.month == month - 1 and e.amount < 0)
        self.add(date(YEAR, month, 5), CHK, -owed, "ONLINE PMT CARDMEMBER SERVICES", "Card payment", 2100,
                 other=CARD, other_desc="PAYMENT THANK YOU")
        self.add(date(YEAR, month, 25), CHK, -rng.randint(5, 30) * 10000 - rng.randint(0, 99), "ONLINE TRANSFER TO SAV 4410",
                 "Transfer to savings", 1010, other=SAV, other_desc="ONLINE TRANSFER FROM CHK 2207")
        self.add(date(YEAR, month, _month_end(month)), SAV, rng.randint(300, 4000), "INTEREST PAID", "Interest", 4910)

    def _income(self, month: int) -> None:
        rng, spec = self.rng, self.spec
        outflow = -sum(e.amount for e in self.events if e.acct == CHK and e.day.month == month and e.amount < 0)
        count = rng.randint(5, 8) if spec.batched else rng.randint(6, 9)
        amounts = _split(rng, int(outflow * rng.uniform(1.03, 1.18)), count)
        for index, amount in enumerate(amounts):
            day = self._day(month)
            if spec.batched and index < 3:
                size = rng.randint(2, 4)
                customers = rng.sample(CUSTOMERS, size)
                parts = tuple(zip((f"Payment - {c}" for c in customers), _split(rng, amount, size)))
                event = self.add(day, CHK, amount, rng.choice(("DEPOSIT", "MOBILE DEPOSIT")), "Customer payments",
                                 spec.income_code, parts=parts)
                event.ledger_day = max(date(YEAR, 1, 1), day - timedelta(days=rng.randint(0, 2)))
            else:
                self.add(day, CHK, amount, f"CARDPOINT PAYOUT {rng.randint(1000, 9999)}", "CardPoint deposit",
                         spec.income_code)

    def _problems(self) -> None:
        """Layer the seeded problems on a finished year. Each one is tagged so truth/ can list it."""
        rng, problems = self.rng, self.spec.problems
        if "personal" in problems:
            for month in rng.sample(range(1, 10), 5):
                self._personal(PERSONAL[0], month, booked=6150)
            for item in PERSONAL[1:3]:
                self._personal(item, rng.randint(1, 9), booked=6450)
        if "missed" in problems or "behind" in problems:
            months = range(BEHIND_FROM_MONTH, 13) if "behind" in problems else range(1, 13)
            for name, code, lo, hi in rng.sample(NEVER_SEEN, 8 if "behind" in problems else 3):
                for _ in range(rng.randint(1, 3) if "behind" in problems else 1):
                    day = self._day(rng.choice(list(months)))
                    self.add(day, CARD, -rng.randint(lo * 100, hi * 100), _descriptor(rng, name, CARD, day),
                             name.title(), code, recorded=False, tags={"never_seen"})
        if "behind" in problems:
            for item in (PERSONAL[0], PERSONAL[3]):
                self._personal(item, rng.randint(BEHIND_FROM_MONTH, 12), booked=None)
        for event in self.events:
            self._spoil(event)
        if "dupes" in problems:
            candidates = [e for e in self.events if e.recorded and e.amount < 0 and not e.other and e.booked is None]
            for event in rng.sample(candidates, 3):
                event.dup = True
        if "one_sided" in problems:
            transfers = [e for e in self.events if e.other == SAV and e.recorded]
            chosen = rng.choice(transfers)
            chosen.booked = 9000
            chosen.tags.add("one_sided")

    def _personal(self, item: tuple[str, int, int], month: int, booked: int | None) -> None:
        name, lo, hi = item
        day = self._day(month)
        event = self.add(day, CARD, -rng_cents(self.rng, lo, hi), _descriptor(self.rng, name, CARD, day),
                         name.title(), 3100, tags={"personal"})
        event.booked = booked
        event.recorded = booked is not None

    def _spoil(self, event: Event) -> None:
        """Apply the per-event problems: behind months, missed lines, unrecorded fees, wrong categories."""
        rng, problems = self.rng, self.spec.problems
        if "behind" in problems and event.day.month >= BEHIND_FROM_MONTH:
            event.recorded = False
            return
        if not event.recorded or event.other or "clean" in problems or "personal" in event.tags:
            return
        if "fee" in event.tags:
            event.recorded = rng.random() >= 0.25
        elif "missed" in problems and not event.parts and rng.random() < 0.015:
            event.recorded = False
        elif "miscat" in problems and event.amount < 0 and event.code >= 5000 and rng.random() < 0.02:
            event.booked = rng.choice([c for c in MISBOOK_CODES if c != event.code])
            event.tags.add("miscat")


def rng_cents(rng: random.Random, lo: int, hi: int) -> int:
    """A random amount in cents between two dollar bounds."""
    return rng.randint(lo * 100, hi * 100)


@dataclass
class Entry:
    """One legacy journal entry: a date, a memo and balanced (account, amount) lines."""

    day: date
    memo: str
    lines: list[tuple[LegacyAccount, int]]
    event: Event | None
    check_no: str = ""
    entry_id: str = ""


def _entries(spec: ClientSpec, events: list[Event], chart: Chart, depreciation: int) -> list[Entry]:
    """Turn events into what the old bookkeeper actually recorded, mistakes included."""
    entries: list[Entry] = []
    for event in events:
        if not event.recorded:
            continue
        bank = chart.pick(ACCT_CODE[event.acct])
        if event.parts:
            for memo, amount in event.parts:
                offset = chart.pick(event.code, memo)
                entries.append(Entry(event.ledger_day or event.day, memo, [(bank, amount), (offset, -amount)], event))
            continue
        offset = chart.pick(event.booked or event.code, event.payee)
        entry = Entry(event.ledger_day or event.day, event.payee, [(bank, event.amount), (offset, -event.amount)],
                      event, event.check_no)
        entries.append(entry)
        if event.dup:
            entries.append(Entry(entry.day, entry.memo, list(entry.lines), event, event.check_no))
    if spec.layout != "C":
        last = BEHIND_FROM_MONTH - 1 if "behind" in spec.problems else 12
        for month in range(1, last + 1):
            lines = [(chart.pick(7000), depreciation), (chart.pick(1590), -depreciation)]
            entries.append(Entry(date(YEAR, month, _month_end(month)), "Monthly depreciation", lines, None))
    entries.sort(key=lambda e: e.day)
    return entries


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)


def _write_ledger(spec: ClientSpec, folder: Path, entries: list[Entry]) -> None:
    """Write the ledger in the client's layout and stamp each entry with the id the parser will see."""
    rows: list[list[str]] = []
    if spec.layout == "A":
        header = ["Txn Date", "Ref", "Acct No", "Acct Name", "Payee/Memo", "Debit", "Credit"]
        for index, entry in enumerate(entries, start=1):
            entry.entry_id = f"JE-{index:05d}"
            for account, amount in entry.lines:
                debit, credit = (plain(amount), "") if amount > 0 else ("", plain(-amount))
                rows.append([entry.day.strftime("%m/%d/%Y"), entry.entry_id, account.number, account.name,
                             entry.memo, debit, credit])
    elif spec.layout == "B":
        header = ["JournalDate", "EntryNo", "Account", "Description", "Amount"]
        for index, entry in enumerate(entries, start=10001):
            entry.entry_id = str(index)
            for account, amount in entry.lines:
                text = plain(amount) if amount > 0 else f"({plain(-amount)})"
                rows.append([entry.day.strftime("%d-%b-%Y"), entry.entry_id, account.label, entry.memo, text])
    else:
        header = ["Date", "Account", "Num", "Payee", "Category", "Payment", "Deposit", "Memo"]
        for index, entry in enumerate(entries, start=2):
            entry.entry_id = f"R{index}"
            (register, amount), (category, _) = entry.lines
            label = f"[{category.name}]" if category.legacy_type in ("Bank", "Credit Card") else category.name
            payment, deposit = ("", plain(amount)) if amount > 0 else (plain(-amount), "")
            day = entry.day
            rows.append([f"{day.month}/{day.day}/{day.year % 100:02d}", register.name, entry.check_no, entry.memo,
                         label, payment, deposit, ""])
    _write_csv(folder / "ledger.csv", header, rows)


def _write_chart_and_opening(spec: ClientSpec, folder: Path, chart: Chart, opening: dict[int, int]) -> None:
    """Write the legacy chart and opening balances using each layout's own conventions."""
    accounts = chart.accounts
    balances = [(chart.pick(code), cents) for code, cents in sorted(opening.items())]
    if spec.layout == "A":
        _write_csv(folder / "coa.csv", ["Acct No", "Account Name", "Type"],
                   [[a.number, a.name, a.legacy_type] for a in accounts])
        _write_csv(folder / "opening_balances.csv", ["Acct No", "Acct Name", "Debit", "Credit"],
                   [[a.number, a.name, plain(c) if c > 0 else "", plain(-c) if c < 0 else ""] for a, c in balances])
    elif spec.layout == "B":
        _write_csv(folder / "coa.csv", ["Account", "Class"], [[a.label, a.legacy_type] for a in accounts])
        _write_csv(folder / "opening_balances.csv", ["Account", "Amount"],
                   [[a.label, plain(c) if c >= 0 else f"({plain(-c)})"] for a, c in balances])
    else:
        # Layout C shows every balance as a positive "natural" number; the account kind implies the side.
        _write_csv(folder / "coa.csv", ["Category", "Kind"], [[a.name, a.legacy_type] for a in accounts])
        debit_kinds = ("Bank", "Asset", "Expense")
        _write_csv(folder / "opening_balances.csv", ["Category", "Balance"],
                   [[a.name, plain(c if a.legacy_type in debit_kinds else -c)] for a, c in balances])


@dataclass(frozen=True)
class BankRow:
    """One statement line and the event side it came from."""

    acct: str
    day: date
    desc: str
    amount: int
    event: Event
    primary: bool


def _bank_rows(events: list[Event], rng: random.Random) -> list[BankRow]:
    """Every event hits one bank account; transfers hit two."""
    rows: list[BankRow] = []
    for event in events:
        rows.append(BankRow(event.acct, event.day, event.bank_desc, event.amount, event, True))
        if event.other:
            landed = min(date(YEAR, 12, 31), event.day + timedelta(days=rng.choice((0, 0, 1))))
            rows.append(BankRow(event.other, landed, event.other_desc, -event.amount, event, False))
    rows.sort(key=lambda r: r.day)
    return rows


def _write_statements(folder: Path, rows: list[BankRow], opening: dict[int, int]) -> dict[int, tuple[str, int]]:
    """Write one statement per account per month. Returns row identity -> (file, row number)."""
    located: dict[int, tuple[str, int]] = {}
    for acct in (CHK, SAV, CARD):
        balance = opening[ACCT_CODE[acct]]
        for month in range(1, 13):
            name = f"bank/{SLUG[acct]}_{YEAR}-{month:02d}.csv"
            lines = [["", "BEGINNING BALANCE", "", plain(balance)]]
            for row in (r for r in rows if r.acct == acct and r.day.month == month):
                balance += row.amount
                located[id(row)] = (name, len(lines) + 2)
                lines.append([row.day.strftime("%m/%d/%Y"), row.desc, plain(row.amount), plain(balance)])
            lines.append(["", "ENDING BALANCE", "", plain(balance)])
            _write_csv(folder / name, ["Date", "Description", "Amount", "Balance"], lines)
    return located


def _opening(spec: ClientSpec, rng: random.Random) -> dict[int, int]:
    """Opening balances by standard code, debit-positive. Capital is the plug that makes them balance."""
    opening = {
        1000: rng.randint(18000, 60000) * 100, 1010: rng.randint(8000, 40000) * 100,
        1100: rng.randint(2000, 15000) * 100, 1500: rng.randint(20000, 90000) * 100,
        2100: -rng.randint(800, 5000) * 100 - rng.randint(0, 99), 2500: -rng.randint(15000, 60000) * 100,
        3200: -rng.randint(5000, 20000) * 100,
    }
    if spec.layout != "C":
        opening[1590] = -rng.randint(4000, 15000) * 100
    opening[3000] = -sum(opening.values())
    if "opening" in spec.problems:
        opening[3000] += 125000
    return opening


def _generate_client(spec: ClientSpec, seed: int, out: Path, truth: dict[str, list[list[str]]]) -> dict[str, int]:
    """Write one client's input files and append its answer key rows to `truth`."""
    rng = random.Random(f"{seed}:{spec.id}")
    folder = out / "input" / spec.id
    opening = _opening(spec, rng)
    events = _Books(spec, rng, -opening[2100]).build()
    codes = set(opening) | {9000, 6990, 3100} | {e.code for e in events} | {e.booked for e in events if e.booked}
    if spec.layout != "C":
        codes |= {7000, 1590}
    chart = Chart(spec, codes)
    entries = _entries(spec, events, chart, rng.randint(200, 900) * 100)
    _write_ledger(spec, folder, entries)
    _write_chart_and_opening(spec, folder, chart, opening)
    rows = _bank_rows(events, rng)
    located = _write_statements(folder, rows, opening)
    meta = {
        "id": spec.id, "name": spec.name, "industry": spec.industry, "sector": spec.sector,
        "bank_accounts": [
            {"slug": SLUG[a], "ledger_account": chart.pick(ACCT_CODE[a]).ref, "kind": "card" if a == CARD else "bank"}
            for a in (CHK, SAV, CARD)
        ],
    }
    (folder / "client.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    _write_truth(spec, chart, entries, rows, located, truth)
    return {"bank_lines": len(rows), "ledger_entries": len(entries), "accounts": len(chart.accounts)}


def _write_truth(spec: ClientSpec, chart: Chart, entries: list[Entry], rows: list[BankRow],
                 located: dict[int, tuple[str, int]], truth: dict[str, list[list[str]]]) -> None:
    """Record the answer key: true mapping, true category per bank line and every seeded problem."""
    for account in chart.accounts:
        truth["coa_mapping"].append([spec.id, account.ref, str(account.code)])
    by_event: dict[int, list[str]] = {}
    for entry in entries:
        if entry.event is not None:
            by_event.setdefault(id(entry.event), []).append(entry.entry_id)
    anomalies = truth["anomalies"]
    for row in rows:
        name, number = located[id(row)]
        event = row.event
        code = event.code if row.primary else ACCT_CODE[event.acct]
        one_sided = "one_sided" in event.tags and not row.primary
        open_line = one_sided or not event.recorded
        truth["bank_categories"].append([spec.id, name, str(number), str(code), "1" if open_line else "0"])
        if one_sided:
            anomalies.append([spec.id, "one_sided_transfer", f"bank:{name}:{number}"])
        if "fee" in event.tags and not event.recorded:
            anomalies.append([spec.id, "unrecorded_fee", f"bank:{name}:{number}"])
    for event in {id(r.event): r.event for r in rows}.values():
        ids = by_event.get(id(event), [])
        if event.dup:
            anomalies.append([spec.id, "duplicate", "|".join(f"ledger:{i}" for i in ids)])
        if "miscat" in event.tags:
            anomalies.append([spec.id, "miscategorized", f"ledger:{ids[0]}", str(event.code)])
        if "personal" in event.tags and event.recorded:
            anomalies.append([spec.id, "personal_expense", f"ledger:{ids[0]}", str(event.code)])
    if "behind" in spec.problems:
        for month in range(BEHIND_FROM_MONTH, 13):
            anomalies.append([spec.id, "behind", f"month:{YEAR}-{month:02d}"])
    if "opening" in spec.problems:
        anomalies.append([spec.id, "opening_imbalance", "client"])


def generate(out: Path, seed: int = 7) -> dict[str, object]:
    """Generate the whole fictional firm under `out` and return a short summary."""
    truth: dict[str, list[list[str]]] = {"coa_mapping": [], "bank_categories": [], "anomalies": []}
    stats = {spec.id: _generate_client(spec, seed, out, truth) for spec in CLIENTS}
    headers = {
        "coa_mapping": ["client", "legacy_ref", "std_code"],
        "bank_categories": ["client", "source_file", "source_row", "std_code", "uncategorized"],
        "anomalies": ["client", "kind", "key", "true_code"],
    }
    for name, rows in truth.items():
        width = len(headers[name])
        _write_csv(out / "truth" / f"{name}.csv", headers[name], [r + [""] * (width - len(r)) for r in rows])
    firm = {"firm": "Harbor & Pine CPAs (fictional)", "seed": seed, "year": YEAR, "clients": len(CLIENTS)}
    (out / "input" / "firm.json").write_text(json.dumps(firm, indent=2) + "\n", encoding="utf-8")
    summary = {"seed": seed, "clients": stats, "bank_lines": sum(s["bank_lines"] for s in stats.values())}
    (out / "truth" / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
