"""Pull Texas residential TDU rates from PUCT and TXU and keep the CSV current.

Latest effective date wins; PUCT wins same-date differences with TXU, with a WARN
naming both rates and any explanatory TXU footnotes. Same-source disagreements
and conflicts with accepted rates in CSV history fail closed.
PUCT reports are checked against its HTML page and average bills.
If TXU is unreachable, report the fallback and continue with PUCT alone.
"""

from __future__ import annotations

import calendar
import csv
import io
import re
import sys
from dataclasses import dataclass, replace
from datetime import date, timedelta
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from pypdf import PdfReader

PAGE_URL = "https://www.puc.texas.gov/industry/electric/rates/tdr/"
FTP_BASE = "https://ftp.puc.texas.gov/public/puct-info/industry/electric/rates/tdr/tdu/"
TXU_PAGE_URL = "https://www.txu.com/help/billing-payments/tdu-charges"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) tdsp-rates/1.0"}

# CSV utility code -> (PDF file stem, label on the PUCT html table)
UTILITIES = {
    "ONCOR": ("Oncor", "Oncor"),
    "CNP": ("CenterPoint", "CenterPoint"),
    "AEPCC": ("AEP", "AEP Central"),
    "AEPNC": ("AEP", "AEP North"),
    "TNMP": ("TNMP", "Texas-New Mexico Power"),
}

TXU_HEADERS = (
    ("ONCOR", "ONCOR"),
    ("CNP", "CENTERPOINT ENERGY"),
    ("AEPCC", "AEP TEXAS CENTRAL"),
    ("AEPNC", "AEP TEXAS NORTH"),
    ("TNMP", "TEXAS - NEW MEXICO POWER"),
    ("LUBBOCK", "LUBBOCK POWER AND LIGHT"),
)

TXU_ALIASES = {
    "ONCOR": ("ONCOR",),
    "CNP": ("CENTERPOINT ENERGY", "CENTERPOINT"),
    "AEPCC": ("AEP TEXAS CENTRAL",),
    "AEPNC": ("AEP TEXAS NORTH",),
    "TNMP": ("TEXAS NEW MEXICO POWER", "TNMP"),
    "LUBBOCK": ("LUBBOCK POWER AND LIGHT", "LUBBOCK POWER & LIGHT", "LP&L"),
}


@dataclass(frozen=True)
class TemporaryCharge:
    marker: int
    name: str
    amount: float  # dollars per kWh
    start: date
    months: int
    raw: str
    monthly: float | None = None  # dollars per month, when the note has a monthly part


@dataclass(frozen=True)
class TxuTable:
    header_markers: tuple[int, ...]
    footnotes: tuple[TemporaryCharge, ...]
    unparsed_footnotes: tuple[str, ...]
    utility_markers: tuple[int, ...] = ()


@dataclass
class Rate:
    utility: str
    monthly: float  # customer charge + metering charge
    per_kwh: float  # volumetric charge as published
    effective: date
    bill_1000: float | None  # published by PUCT, calculated for TXU, absent for CSV
    source: str
    puct_published_bill: bool = False
    txu_table: TxuTable | None = None
    origin: str | None = None

    @property
    def derived_per_kwh(self) -> float:
        """per-kWh implied by the published average bill. Catches rounded volumetrics."""
        return round((self.bill_1000 - self.monthly) / 1000, 6)


def _f(s: str) -> float:
    return float(s.replace(",", "").replace("$", "").strip())


_BUNDLE: str | None = None


def _ca_bundle() -> str:
    """certifi plus one intermediate the PUCT's server fails to send.

    puc.texas.gov chains through SSL.com's TLS Transit ECC CA R2, but serves the
    copy cross-signed by Comodo's AAA Certificate Services, a root Mozilla (and so
    certifi, and so most Linux images) dropped. Browsers paper over it by fetching
    the alternate path; requests will not. certs/ssl-com-tls-transit-ecc-r2.pem is
    that same CA as issued by SSL.com TLS ECC Root CA 2022, which certifi does
    trust, so the chain completes. Expires 2037-10-17.
    """
    global _BUNDLE
    if _BUNDLE is None:
        import atexit
        import os
        import tempfile

        import certifi
        extra = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "certs", "ssl-com-tls-transit-ecc-r2.pem")
        fd, path = tempfile.mkstemp(suffix="-ca.pem")
        with os.fdopen(fd, "w") as out:
            out.write(open(certifi.where()).read().rstrip() + "\n")
            out.write(open(extra).read().rstrip() + "\n")
        atexit.register(lambda: os.path.exists(path) and os.unlink(path))
        _BUNDLE = path
    return _BUNDLE


def _get(url: str) -> requests.Response:
    r = requests.get(url, headers=UA, timeout=60, verify=_ca_bundle())
    r.raise_for_status()
    return r


def _pdf_text(stem: str) -> str:
    raw = _get(f"{FTP_BASE}{stem}_Rate_Report.pdf").content
    reader = PdfReader(io.BytesIO(raw))
    return "\n".join(p.extract_text() or "" for p in reader.pages)


def _effective_date(text: str) -> date:
    m = re.search(r"(?:As of|Effective|Rates Report)\s*:?\s*"
                  r"([A-Z][a-z]+ \d{1,2},? \d{4}|\d{1,2}/\d{1,2}/\d{4})", text)
    if not m:
        raise ValueError("no effective date found in report")
    raw = m.group(1).replace(",", "")
    for fmt in ("%B %d %Y", "%m/%d/%Y"):
        try:
            from datetime import datetime
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unparsed effective date: {raw!r}")


def _residential_block(text: str) -> str:
    """Everything above the 500 kWh average-bill line.

    Residential is the first class in every one of these reports and the average-bill
    lines close it out, so the charge rows above that line are the residential ones.
    Class labels sit in merged cells that don't survive text extraction, so we anchor
    on the bill line instead. One of each charge row must be present, or we bail.
    """
    m = re.search(r"Average Residential Customer Bill \(500", text)
    if not m:
        raise ValueError("no 500 kWh average-bill line; report layout changed")
    block = text[: m.start()]
    for label in (r"Customer Charge", r"Metering\s+Charge", r"Volumetric Charge"):
        n = len(re.findall(label, block))
        if n != 1:
            raise ValueError(f"expected 1 {label!r} row above the residential "
                             f"average bill, found {n}; report layout changed")
    return block


def _amounts(label: str, hay: str, stem: str) -> list[float]:
    """Every dollar amount on the line a label appears on.

    The reports put the $ on either side of the number and pad with spaces, so
    reading the line and pulling the decimals out beats matching a money pattern.
    """
    m = re.search(label + r"[^\n]*", hay)
    if not m:
        raise ValueError(f"{stem}: no row for {label!r}; report layout changed")
    vals = [_f(v) for v in re.findall(r"[\d,]+\.\d+", m.group(0))]
    if not vals:
        raise ValueError(f"{stem}: no amount on the {label!r} row")
    return vals


def parse_pdf(csv_code: str) -> Rate:
    stem, _ = UTILITIES[csv_code]
    text = _pdf_text(stem)
    eff = _effective_date(text)
    block = _residential_block(text)
    # AEP files one report with two columns, Central then North.
    col = 1 if csv_code == "AEPNC" else 0
    cols = 2 if stem == "AEP" else 1

    def val(label: str, hay: str) -> float:
        vals = _amounts(label, hay, stem)
        if len(vals) != cols:
            raise ValueError(f"{stem}: expected {cols} amount(s) on the {label!r} "
                             f"row, got {vals}; report layout changed")
        return vals[col]

    monthly = val(r"Customer Charge", block) + val(r"Metering\s+Charge", block)
    per_kwh = val(r"Volumetric Charge", block)
    bill_1000 = val(r"Average Residential Customer Bill \(1,?000 kWh\)", text)

    return Rate(csv_code, round(monthly, 2), per_kwh, eff, bill_1000,
                f"{stem}_Rate_Report.pdf", puct_published_bill=True)


def parse_html() -> tuple[dict[str, dict[str, float]], date | None]:
    """Residential rows off the PUCT web table, keyed by CSV utility code."""
    soup = BeautifulSoup(_get(PAGE_URL).text, "html.parser")
    table = soup.find("table")
    if table is None:
        raise ValueError("no table on the PUCT rates page")

    rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            for tr in table.find_all("tr")]

    header = next((r for r in rows if any("Oncor" in c for c in r)), None)
    if not header:
        raise ValueError("no utility header row")
    col = {}
    for code, (_, label) in UTILITIES.items():
        idx = next((i for i, c in enumerate(header) if label.lower() in c.lower()), None)
        if idx is None:
            raise ValueError(f"utility column not found on page: {label}")
        col[code] = idx

    def row(pattern: str) -> list[str]:
        for r in rows:
            if r and re.search(pattern, r[0], re.I):
                return r
        raise ValueError(f"row not found on page: {pattern}")

    cust, meter = row(r"^Customer Charge"), row(r"^Metering Charge")
    vol, bill = row(r"^Volumetric"), row(r"1,?000 kWh")

    out = {}
    for code, i in col.items():
        cents = re.search(r"([\d.]+)\s*¢", vol[i])
        out[code] = {
            "monthly": round(_f(cust[i]) + _f(meter[i]), 2),
            "per_kwh": round(float(cents.group(1)) / 100, 8) if cents else _f(vol[i]),
            "bill_1000": _f(bill[i]),
        }

    m = re.search(r"As of ([A-Z][a-z]+ \d{1,2}, \d{4})", soup.get_text(" ", strip=True))
    eff = None
    if m:
        from datetime import datetime
        eff = datetime.strptime(m.group(1), "%B %d, %Y").date()
    return out, eff


def fetch_all(strict: bool = True) -> list[Rate]:
    # `strict` is retained for CLI/API compatibility; PUCT conflicts fail closed.
    html, html_eff = parse_html()
    rates, problems = [], []
    for code in UTILITIES:
        r = parse_pdf(code)
        h = html[code]

        if html_eff is None or html_eff == r.effective:
            if not _same_charges(h["monthly"], h["per_kwh"], r):
                problems.append(f"{code}: same-date/undated PUCT page disagrees with PDF: "
                                f"${h['monthly']}/{h['per_kwh']} vs ${r.monthly}/{r.per_kwh}")
        # PUCT's own average bill must reconcile with the charges it publishes,
        # allowing for a volumetric printed at low precision (AEP does this).
        if abs(r.monthly + 1000 * r.per_kwh - r.bill_1000) > 0.505:
            problems.append(
                f"{code}: ${r.bill_1000} avg bill doesn't reconcile with "
                f"${r.monthly} + 1000 x {r.per_kwh}")
        rates.append(r)
        if html_eff is not None:
            if abs(h["monthly"] + 1000 * h["per_kwh"] - h["bill_1000"]) > 0.505:
                problems.append(f"{code}: PUCT page average bill doesn't reconcile")
            # Retain both dates until merge_sources has checked all conflicts.
            rates.append(Rate(code, h["monthly"], h["per_kwh"], html_eff,
                              h["bill_1000"], PAGE_URL, puct_published_bill=True))

    if problems:
        raise SystemExit("SOURCE DISAGREEMENT, refusing to write:\n  " + "\n  ".join(problems))
    return rates


# --- TXU charge sheet --------------------------------------------------

def _txu_pdf_url(page_html: str) -> str:
    soup = BeautifulSoup(page_html, "html.parser")
    hrefs = [a.get("href") for a in soup.find_all("a")
             if a.get("href") and "_RES_WEB_" in a.get("href").upper()
             and a.get("href").lower().split("?")[0].endswith(".pdf")]
    if len(hrefs) != 1:
        raise ValueError(f"TXU page: expected exactly one residential PDF link, found {len(hrefs)}")
    return urljoin(TXU_PAGE_URL, hrefs[0])


# Remove markers before assembling wrapped names, including standalone markers.
# Retain their column attachment for unattributed-marker diagnostics.
_SUPERSCRIPTS = str.maketrans("¹²³⁴⁵⁶⁷⁸⁹⁰", "1234567890")
_MARKERS = r"[0-9¹²³⁴⁵⁶⁷⁸⁹⁰]+(?:[ \t]*,[ \t]*[0-9¹²³⁴⁵⁶⁷⁸⁹⁰]+)*|[*†‡]"


def _txu_header_details(text: str) -> tuple[list[str], tuple[int, ...], list[tuple[int, ...]]]:
    """Rebuild wrapped names using the monthly total's dollar-cell positions."""
    title = re.search(r"^.*TDU Delivery Charges\s+\(Total Per Month & Total Per kWh by TDU\).*$",
                      text, re.I | re.M)
    ruler = re.search(r"^.*Total\s+TDU\s+Charges\s+Per\s+Month[^:\n]*:.*$", text, re.I | re.M)
    if not title or not ruler or ruler.start() <= title.end():
        raise ValueError(f"TXU table header: could not find title and column ruler; read {text!r}")

    dollar_x = [m.start() for m in re.finditer(r"\$", ruler.group(0))]
    if len(dollar_x) < 2:
        raise ValueError(f"TXU table header: insufficient columns in ruler {ruler.group(0)!r}")

    after_title = text.find("\n", title.end())
    ends = [m.start() for pattern in (r"^\s*Customer\s+Charge", r"^\s*TDU Delivery Charges Per Month:")
            if (m := re.search(pattern, text[after_title + 1:ruler.start()], re.I | re.M))]
    if not ends:
        raise ValueError(f"TXU table header: could not isolate header before value rows; read {text!r}")
    header = text[after_title + 1:after_title + 1 + min(ends)]

    first_edge = dollar_x[0] - (dollar_x[1] - dollar_x[0]) // 2
    boundaries = [first_edge] + [(a + b) // 2 for a, b in zip(dollar_x, dollar_x[1:])] + [10**9]
    columns: list[list[str]] = [[] for _ in dollar_x]
    markers = set()
    column_markers = [set() for _ in dollar_x]
    for line in header.splitlines():
        for chunk in re.finditer(r"\S+(?: \S+)*", line):
            clean = re.sub(_MARKERS, "", chunk.group()).strip()
            if clean and chunk.start() < boundaries[0]:
                continue
            numbers = {int(n) for marker in re.finditer(_MARKERS, chunk.group())
                       for n in re.findall(r"[0-9]+", marker.group().translate(_SUPERSCRIPTS))}
            markers.update(numbers)
            overlaps = [max(0, min(chunk.end(), boundaries[i + 1])
                                - max(chunk.start(), boundaries[i]))
                        for i in range(len(columns))]
            if clean and max(overlaps):
                column = overlaps.index(max(overlaps))
                columns[column].append(clean)
                # A marker belongs to a utility only when it is printed on that
                # utility's name text. A standalone marker's position is ambiguous.
                column_markers[column].update(numbers)

    names = [re.sub(r"\s+", " ", " ".join(chunks).upper()).strip() for chunks in columns]
    return names, tuple(sorted(markers)), [tuple(sorted(m)) for m in column_markers]


def _txu_header(text: str) -> tuple[list[str], tuple[int, ...]]:
    names, markers, _ = _txu_header_details(text)
    return names, markers


def _txu_header_names(text: str) -> list[str]:
    return _txu_header(text)[0]


def _txu_name(name: str) -> str:
    return " ".join(re.sub(r"[^A-Z0-9\s]", " ", name.upper()).split())


def _txu_header_order(text: str) -> list[str | None]:
    """Map names to columns; every published PUCT TDU must occur exactly once."""
    names = _txu_header_names(text)
    aliases = {_txu_name(alias): code for code, labels in TXU_ALIASES.items() for alias in labels}
    order = [aliases.get(_txu_name(name)) for name in names]
    for code in UTILITIES:
        if order.count(code) != 1:
            raise ValueError(f"TXU table header: expected utility {code!r} exactly once, "
                             f"found {order.count(code)}; names read per column: {names!r}")
    if order.count("LUBBOCK") > 1:
        raise ValueError(f"TXU table header: duplicate LUBBOCK; names read per column: {names!r}")
    if "LUBBOCK" not in order:
        print(f"WARN TXU table: LUBBOCK missing; names read per column: {names!r}")
    for name, code in zip(names, order):
        if code is None:
            print(f"WARN TXU table: skipping unrecognised column {name!r}; names read: {names!r}")
    return order


def _txu_row(text: str, label: str, count: int) -> list[float]:
    # Only marker characters may intervene between the label and its colon.
    marker_chars = r"[ \t0-9¹²³⁴⁵⁶⁷⁸⁹⁰,*†‡]*"
    matches = list(re.finditer(label + marker_chars + r":([^\n]*)", text, re.I))
    if len(matches) != 1:
        raise ValueError(f"TXU table: expected exactly one {label!r} row, got {len(matches)}; "
                         f"table read: {text!r}")
    match = matches[0]
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    line = text[line_start:line_end if line_end != -1 else len(text)]
    # Parse complete cells, not just any decimals in arbitrary text. This avoids
    # silently accepting malformed/sign-flipped numbers or borrowing footnotes.
    tail = re.sub(r"^[ \t]*(?:[¹²³⁴⁵⁶⁷⁸⁹⁰*†‡]+|[0-9]+(?:,[0-9]+)*(?=[ \t]+|\$))?[ \t]*",
                  "", match.group(1))
    number = r"(-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d+)"
    unit = r"\$\s*" + number if "Month" in label else number + r"\s*¢"
    cells = list(re.finditer(unit, tail))
    residue = re.sub(unit, "", tail).strip()
    vals = [float(cell.group(1).replace(",", "")) for cell in cells]
    if len(vals) != count or residue:
        raise ValueError(f"TXU table: expected {count} values on {label!r}, got {vals}; rejected line {line!r}")
    return vals


def _txu_footnotes(text: str) -> tuple[tuple[TemporaryCharge, ...], tuple[str, ...]]:
    """Read numbered, possibly wrapped notes; warn on unparsed exclusions."""
    from datetime import datetime
    notes, unparsed = [], []
    # Start after the totals so a standalone header marker cannot become a note.
    totals = list(re.finditer(r"Total\s+TDU\s+Charges\s+Per\s+kWh[^\n]*", text, re.I))
    tail = text[totals[-1].end():] if totals else ""
    tail = re.split(r"Prior\s+TDU\s+Delivery\s+Charges:", tail, flags=re.I)[0]
    blocks = re.split(r"(?m)(?=^[ \t]*[0-9¹²³⁴⁵⁶⁷⁸⁹⁰]+[ \t]+\S)", tail)
    for raw in blocks:
        raw = raw.strip()
        if not re.search(r"not\s+reflected", raw, re.I):
            continue
        flat = " ".join(raw.split())
        pattern = (r"([0-9¹²³⁴⁵⁶⁷⁸⁹⁰]+)\s+For\s+(\d+)\s+months?\s*,?\s*beginning\s+"
                   r"(\d{1,2}/\d{1,2}/(?:\d{4}|\d{2})|[A-Za-z]+\s+\d{1,2},?\s+\d{4})"
                   r"\s*,?\s*invoices\s+include\s+an?\s+(.+?)\s+of\s+"
                   r"(?:(-?\d+(?:\.\d+)?)\s*¢|\$\s*(-?\d+(?:\.\d+)?)|(-?\d+(?:\.\d+)?)\s*\$)"
                   r"\s+per\s+kWh"
                   r"(?:\s+and\s+(?:an?\s+)?(?:[A-Za-z][A-Za-z ]*?\s+)?of\s+"
                   r"(?:(-?\d+(?:\.\d+)?)\s*¢|\$\s*(-?\d+(?:\.\d+)?))\s+per\s+month)?"
                   r"\s+not\s+reflected\s+in\s+values\s+above\.?")
        match = re.fullmatch(pattern, flat, re.I)
        try:
            if not match:
                raise ValueError("unrecognised wording")
            (marker, months, start, name, cents, dollars, suffix_dollars,
             monthly_cents, monthly_dollars) = match.groups()
            parsed_date = None
            for fmt in ("%m/%d/%y", "%m/%d/%Y", "%B %d %Y"):
                try:
                    parsed_date = datetime.strptime(start.replace(",", ""), fmt).date()
                    break
                except ValueError:
                    pass
            if parsed_date is None or int(months) < 1:
                raise ValueError("invalid date or duration")
            amount = float(cents) / 100 if cents is not None else float(dollars or suffix_dollars)
            monthly = (float(monthly_cents) / 100 if monthly_cents is not None
                       else float(monthly_dollars) if monthly_dollars is not None else None)
            # A credit lowers the invoice whichever way the sheet signs it.
            if re.search(r"\bcredit\b", name, re.I):
                amount = -abs(amount)
                monthly = -abs(monthly) if monthly is not None else None
            notes.append(TemporaryCharge(int(marker.translate(_SUPERSCRIPTS)), name,
                                         round(amount, 8), parsed_date, int(months), raw,
                                         round(monthly, 4) if monthly is not None else None))
        except ValueError:
            print(f"WARN TXU unparsed temporary-charge footnote: {raw}")
            unparsed.append(raw)
    return tuple(notes), tuple(unparsed)


def parse_txu_text(text: str, source: str = "TXU residential charge sheet",
                   today: date | None = None) -> list[Rate]:
    """Validate every plausibly dated table, warning about far-future dates."""
    from datetime import datetime
    today = today if today is not None else date.today()
    latest = today + timedelta(days=120)
    titles = list(re.finditer(
        r"^.*TDU Delivery Charges\s+\(Total Per Month & Total Per kWh by TDU\).*$",
        text, re.I | re.M))
    date_pattern = r"Updated\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})"
    marks = list(re.finditer(date_pattern, text, re.I))
    if not marks:
        raise ValueError(f"TXU sheet: no Updated date found; read {text!r}")
    if len(titles) != len(marks) or marks[0].start() < titles[0].start():
        raise ValueError(f"TXU sheet: expected one dated table per title; read {text!r}")
    rates = []
    for i, title in enumerate(titles):
        end = titles[i + 1].start() if i + 1 < len(titles) else len(text)
        table = text[title.start():end]
        dates = re.findall(date_pattern, table, re.I)
        if len(dates) != 1:
            raise ValueError(f"TXU table: expected exactly one Updated date; read {table!r}")
        try:
            eff = datetime.strptime(re.sub(r"\s+", " ", dates[0]).title(), "%B %d, %Y").date()
        except ValueError as exc:
            raise ValueError(f"TXU table: invalid Updated date {dates[0]!r}") from exc
        if eff > latest:
            print(f"WARN TXU table from {source}: skipping Updated {_s(eff)}; "
                  f"more than 120 days after today ({_s(today)}), likely a source date typo")
            continue
        order = _txu_header_order(table)
        monthly = _txu_row(table, r"Total\s+TDU\s+Charges\s+Per\s+Month", len(order))
        cents = _txu_row(table, r"Total\s+TDU\s+Charges\s+Per\s+kWh", len(order))
        footnotes, unparsed = _txu_footnotes(table)
        _, markers, column_markers = _txu_header_details(table)
        rates.extend(Rate(code, round(monthly[j], 2), round(cents[j] / 100, 8), eff,
                          round(monthly[j] + 10 * cents[j], 2), source,
                          txu_table=TxuTable(markers, footnotes, unparsed, column_markers[j]))
                     for j, code in enumerate(order) if code is not None)
    if not rates:
        raise ValueError(f"TXU sheet from {source}: no usable tables; all Updated dates are "
                         f"more than 120 days after today ({_s(today)}); refusing to use future rates")
    return rates


def fetch_txu() -> list[Rate]:
    page = _get(TXU_PAGE_URL).text
    pdf_url = _txu_pdf_url(page)
    reader = PdfReader(io.BytesIO(_get(pdf_url).content))
    # Layout mode keeps each table row together, which lets the parser verify that
    # exactly one value per column follows each total, without borrowing later rows.
    text = "\n".join(page.extract_text(extraction_mode="layout") or ""
                     for page in reader.pages)
    return parse_txu_text(text, pdf_url)


def _with_charge(base: Rate, per_kwh: float, monthly: float | None) -> Rate:
    return replace(base, per_kwh=base.per_kwh + per_kwh,
                   monthly=round(base.monthly + (monthly or 0), 2))


def _includes_charge(puct: Rate, base: Rate, per_kwh: float, monthly: float | None) -> bool:
    """PUCT's figure equals the base plus the charge (per kWh and any monthly part)."""
    combined = _with_charge(base, per_kwh, monthly)
    if abs(puct.monthly - combined.monthly) >= 0.005:
        return False
    return (abs(combined.per_kwh - puct.per_kwh) <= 1e-6 + 1e-12
            or _same_rate(puct, combined))


def _matching_footnotes(puct: Rate, base: Rate) -> list[TemporaryCharge]:
    if base.txu_table is None:
        return []
    return [note for note in base.txu_table.footnotes
            if note.start == puct.effective == base.effective
            and _includes_charge(puct, base, note.amount, note.monthly)]


def _csv_footnote(row: dict, base: Rate) -> TemporaryCharge | None:
    """Explain a same-date CSV total using exactly one note from its TXU table."""
    if (base.txu_table is None or row["utility"] != base.utility
            or not row["startDate"] or _d(row["startDate"]) != base.effective):
        return None
    # CSV history has no published bill; never manufacture rounding evidence.
    stored = Rate(base.utility, float(row["monthly"]), float(row["perKwh"]),
                  base.effective, None, "CSV")
    matches = _matching_footnotes(stored, base)
    return matches[0] if len(matches) == 1 else None


def _difference_warning(puct: Rate, txu: Rate, notes: list[TemporaryCharge]) -> None:
    gap = f"gap {puct.per_kwh - txu.per_kwh:.8f}"
    if abs(puct.monthly - txu.monthly) >= 0.005:
        gap += f", monthly gap ${puct.monthly - txu.monthly:.2f}"
    explanations = []
    for note in notes:
        monthly = f" and ${note.monthly:g}/month" if note.monthly is not None else ""
        duration = f"{note.months} month" + ("s" if note.months != 1 else "")
        explanations.append(f"TXU footnote {note.marker} {note.name} "
                            f"{note.amount * 100:g}¢{monthly} for {duration}")
    if explanations:
        gap += " = " + "; ".join(explanations)
    print(f"WARN {puct.utility} {_s(puct.effective)}: "
          f"PUCT ${puct.monthly:.2f}/{puct.per_kwh:.8f} vs "
          f"TXU ${txu.monthly:.2f}/{txu.per_kwh:.8f} ({gap}); using PUCT")


def merge_sources(puct: list[Rate], txu: list[Rate], rows: list[dict] | None = None
                  ) -> tuple[list[Rate], list[str]]:
    """Check each source, prefer PUCT on differences, then select the latest date."""
    groups = {}
    for origin, candidates in (("PUCT", puct), ("TXU", txu)):
        for r in candidates:
            groups.setdefault((r.utility, r.effective), {}).setdefault(origin, []).append(r)

    def precise(candidates: list[Rate]) -> Rate:
        return next((r for r in candidates if r.per_kwh != round(r.per_kwh, 3)), candidates[0])

    # Check every pair within each source first: a rounded PUCT value must not
    # conceal two disagreeing TXU tables, even when both agree with PUCT.
    for sources in groups.values():
        for origin, candidates in sources.items():
            for i, r in enumerate(candidates):
                for previous in candidates[:i]:
                    if not _same_rate(previous, r):
                        raise SystemExit(
                            f"SOURCE CONFLICT for {r.utility} on {_s(r.effective)}: "
                            f"{origin} ${previous.monthly:.2f}/{previous.per_kwh:.8f} vs "
                            f"{origin} ${r.monthly:.2f}/{r.per_kwh:.8f}; "
                            "same-source disagreement; refusing to write")

    dated, agreed, checked = {}, set(), []
    for key, sources in groups.items():
        published, supplier = sources.get("PUCT", []), sources.get("TXU", [])
        if published and supplier and any(not _same_rate(p, t) for p in published for t in supplier):
            p, t = precise(published), precise(supplier)
            notes = list(dict.fromkeys(note for base in supplier for note in _matching_footnotes(p, base)))
            _difference_warning(p, t, notes)
            losing = (f"${t.monthly:.2f}/" if abs(p.monthly - t.monthly) >= 0.005 else "")
            dated[key] = replace(p, origin=f"PUCT; TXU differs: {losing}{t.per_kwh:g}")
            checked.append(dated[key])
        else:
            dated[key] = precise(published + supplier)
            checked.extend(published + supplier)
            if published and supplier:
                agreed.add(key)

    seen_notes = set()
    for base in txu:
        for note in base.txu_table.footnotes if base.txu_table else ():
            key = (base.source, base.effective, note)
            if key in seen_notes:
                continue
            seen_notes.add(key)
            table = [r for r in txu if r.source == base.source and r.effective == base.effective]
            attached = any(r.txu_table and note.marker in r.txu_table.utility_markers for r in table)
            explained = any(note in _matching_footnotes(p, r) for r in table for p in puct
                            if p.utility == r.utility and p.effective == r.effective)
            explained = explained or any(_csv_footnote(row, r) == note
                                         for r in table for row in rows or [])
            if not attached and not explained:
                print(f"WARN TXU footnote {note.marker} {note.name} {note.amount * 100:g}¢ "
                      f"(table {_s(base.effective)}) could not be attributed to a utility "
                      f"(marker not attached to a name): {note.raw}")
    if rows is not None:
        # Keep every date and agreeing source check; replace cross-source
        # differences with the accepted PUCT rate, excluding TXU's losing value.
        validate_csv_sources(checked, rows)
    newest = {}
    for rate in dated.values():
        if rate.utility not in newest or rate.effective > newest[rate.utility].effective:
            newest[rate.utility] = rate
    accepted = list(newest.values())
    agreements = [r.utility for r in accepted if (r.utility, r.effective) in agreed]
    return accepted, agreements


def _same_charges(monthly: float, per_kwh: float, rate: Rate) -> bool:
    return abs(monthly - rate.monthly) < 0.005 and abs(per_kwh - rate.per_kwh) < 1e-9


def _same_rate(a: Rate, b: Rate) -> bool:
    """Allow a rounded PUCT rate only when its published bill supports precision."""
    if _same_charges(a.monthly, a.per_kwh, b):
        return True
    if not abs(a.monthly - b.monthly) < 0.005:
        return False
    a_rounded = a.per_kwh == round(a.per_kwh, 3)
    b_rounded = b.per_kwh == round(b.per_kwh, 3)
    if a_rounded == b_rounded:
        return False
    low, precise = (a, b) if a_rounded else (b, a)
    return (low.per_kwh == round(precise.per_kwh, 3)
            and low.puct_published_bill
            and low.bill_1000 is not None
            and abs(low.derived_per_kwh - precise.per_kwh) <= 2e-5 + 1e-12)


def validate_txu_sanity(rates: list[Rate], rows: list[dict]) -> None:
    """Require at least one exact match to a rate already stored in the CSV."""
    for effective in {r.effective for r in rates}:
        table = [r for r in rates if r.effective == effective]
        if not any(row["utility"] == r.utility
                   and _same_charges(float(row["monthly"]), float(row["perKwh"]), r)
                   for r in table for row in rows):
            raise SystemExit(f"TXU SANITY CHECK FAILED on {_s(effective)}: "
                             "no utility matches any rate on file; refusing to write")


def validate_csv_sources(rates: list[Rate], rows: list[dict]) -> None:
    """Check history, allowing CSV totals explained by one same-date TXU note."""
    for r in rates:
        for row in rows:
            if (row["utility"] == r.utility and row["startDate"]
                    and _d(row["startDate"]) == r.effective
                    and not _same_rate(Rate(r.utility, float(row["monthly"]),
                                            float(row["perKwh"]), r.effective, None, "CSV"), r)
                    and _csv_footnote(row, r) is None):
                raise SystemExit(
                    f"SOURCE CONFLICT for {r.utility} on {_s(r.effective)}: "
                    f"CSV ${row['monthly']}/{row['perKwh']} vs {r.source} "
                    f"${r.monthly:.2f}/{r.per_kwh:.8f}; refusing to rewrite history")



# --- CSV ----------------------------------------------------------------

FIELDS = ["utility", "monthly", "perKwh", "startDate", "endDate"]


def _d(s: str) -> date:
    from datetime import datetime
    return datetime.strptime(s.strip(), "%m/%d/%Y").date()


def _s(d: date) -> str:
    return d.strftime("%m/%d/%Y")


def season_end(start: date) -> date:
    """Texas TDU rates reset Mar 1 and Sep 1; rows run to the next boundary."""
    if 3 <= start.month <= 8:
        return date(start.year, 8, 31)
    year = start.year + 1 if start.month >= 9 else start.year
    return date(year, 2, calendar.monthrange(year, 2)[1])


def read_csv(path: str) -> list[dict]:
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    if rows and list(rows[0].keys()) != FIELDS:
        raise SystemExit(f"unexpected CSV columns: {list(rows[0].keys())}")
    return rows


def uncovered(rows: list[dict], today: date) -> list[str]:
    """Texas TDUs with no row in force on `today`. Must always be empty."""
    missing = []
    for utility in UTILITIES:
        covered = any(
            row["utility"] == utility
            and row["startDate"]
            and row["endDate"]
            and _d(row["startDate"]) <= today <= _d(row["endDate"])
            for row in rows
        )
        if not covered:
            missing.append(utility)
    return missing


def projected(rows, closes, adds, extends) -> list[dict]:
    """Return the CSV rows after applying a plan, without mutating `rows`."""
    end_dates = {id(row): end for row, end in [*closes, *extends]}
    result = [dict(row, endDate=end_dates.get(id(row), row["endDate"]))
              for row in rows]
    result.extend(dict(row) for row in adds)
    return result


def latest(rows: list[dict], utility: str) -> dict | None:
    hits = [r for r in rows if r["utility"] == utility]
    return max(hits, key=lambda r: _d(r["startDate"])) if hits else None


def _coverage_failure(rows: list[dict], today: date) -> SystemExit | None:
    """Explain any uncovered Texas TDUs in a form suitable for a hard failure."""
    missing = uncovered(rows, today)
    if not missing:
        return None
    details = []
    for utility in missing:
        dated = [row for row in rows if row["utility"] == utility
                 and row["startDate"] and row["endDate"]]
        if dated:
            newest = max(dated, key=lambda row: _d(row["startDate"]))
            details.append(f"{utility}: newest row ends {newest['endDate']}")
        else:
            details.append(f"{utility}: no dated rows")
    return SystemExit(
        "UNCOVERED TDU RATE(S), refusing to write:\n  "
        + "\n  ".join(details)
        + "\nThe rate could not be extended or appended from PUCT or TXU; "
        "a human has to look.")


def plan_updates(rows: list[dict], rates: list[Rate], per_kwh_decimals: int = 8):
    """Rows to close, append, or extend without duplicating an unchanged rate."""
    closes, adds, unchanged, ahead, extends = [], [], [], [], []
    for r in rates:
        cur = latest(rows, r.utility)
        new_kwh = f"{r.per_kwh:.{max(6, per_kwh_decimals)}f}".rstrip("0")
        new_kwh = new_kwh.ljust(new_kwh.index(".") + 7, "0")
        new_monthly = f"{r.monthly:.2f}"
        if cur and _d(cur["startDate"]) > r.effective:
            ahead.append((r, cur))
            continue
        if cur and _same_rate(Rate(r.utility, float(cur["monthly"]),
                                  float(cur["perKwh"]), _d(cur["startDate"]), None, "CSV"), r):
            end = _s(season_end(r.effective))
            if _d(cur["endDate"]) < _d(end):
                extends.append((cur, end))
            else:
                unchanged.append((r, cur))
            continue
        if cur and _d(cur["startDate"]) == r.effective:
            raise SystemExit(
                f"SOURCE CONFLICT for {r.utility}: existing row starts {cur['startDate']} "
                f"but {r.source!r} has different rates on {_s(r.effective)}. "
                "Refusing to rewrite history.")
        if cur:
            closes.append((cur, _s(r.effective - timedelta(days=1))))
        adds.append({
            "utility": r.utility,
            "monthly": new_monthly,
            "perKwh": new_kwh,
            "startDate": _s(r.effective),
            "endDate": _s(season_end(r.effective)),
        })
    return closes, adds, unchanged, ahead, extends


def apply_updates(path: str, closes, adds, extends=()) -> None:
    """Edit in place at the line level so untouched rows stay byte-identical.

    The file is version-controlled and shipped, so the diff should show only the
    rows that actually changed - no reflowed line endings, no requoting.
    """
    with open(path, newline="") as f:
        lines = f.read().splitlines(keepends=True)
    term = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"

    for target, end in [*closes, *extends]:
        old = ",".join(target[k] for k in FIELDS)
        hits = [i for i, ln in enumerate(lines) if ln.rstrip("\r\n") == old]
        if len(hits) != 1:
            raise SystemExit(f"expected 1 line matching {old!r}, found {len(hits)}")
        target = dict(target, endDate=end)
        lines[hits[0]] = ",".join(target[k] for k in FIELDS) + term

    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += term
    lines += [",".join(row[k] for k in FIELDS) + term for row in adds]

    with open(path, "w", newline="") as f:
        f.writelines(lines)


def main(argv: list[str]) -> int:
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("csv", nargs="?", help="tdsp_charges.csv to check or update")
    p.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    p.add_argument("--today", help="MM/DD/YYYY, for coverage testing")
    p.add_argument("--no-strict", action="store_true",
                   help="deprecated compatibility flag; same-source and CSV conflicts still fail closed")
    a = p.parse_args(argv)

    today = _d(a.today) if a.today else date.today()

    puct = fetch_all(strict=not a.no_strict)
    txu = []
    try:
        txu = fetch_txu()
    except requests.RequestException as exc:
        print(f"WARN TXU unreachable; falling back to PUCT alone: {exc}")

    # Conflict checking precedes newest-date selection, including older TXU tables.
    rows = read_csv(a.csv) if a.csv else []
    rates, agreements = merge_sources(puct, txu, rows)
    if txu and rows:
        validate_txu_sanity(txu, rows)

    def origin(r):
        if r.origin:
            return r.origin
        if r.utility in agreements:
            return "PUCT + TXU"
        return "TXU" if r in txu else "PUCT"

    print("Residential TDU rates (PUCT + TXU; latest effective date wins)\n")
    for r in rates:
        note = ""
        # the average bill is published to the cent, so 1e-5 of slack is rounding,
        # not a rounded volumetric
        if r.bill_1000 is not None and abs(r.derived_per_kwh - r.per_kwh) > 1.1e-5:
            note = (f"   (published volumetric is rounded; the ${r.bill_1000} average bill "
                    f"implies {r.derived_per_kwh})")
        print(f"  {r.utility:7} monthly ${r.monthly:>5.2f}   perKwh {r.per_kwh:.8f}  "
              f"effective {_s(r.effective)}  [{origin(r)}]{note}")

    if not a.csv:
        return 0

    closes, adds, unchanged, ahead, extends = plan_updates(rows, rates)
    print()
    for r, cur in unchanged:
        print(f"  = {r.utility:6} unchanged ({cur['startDate']}-{cur['endDate']}; {origin(r)})")
    for r, cur in ahead:
        print(f"  ! {r.utility:6} ahead: kept ours {cur['startDate']} monthly "
              f"${float(cur['monthly']):.2f} perKwh {float(cur['perKwh']):.6f}; "
              f"report says {_s(r.effective)} monthly ${r.monthly:.2f} "
              f"perKwh {r.per_kwh:.8f} [{origin(r)}]")
    for cur, end in closes:
        print(f"  ~ close  {cur['utility']:6} {cur['startDate']}-{cur['endDate']} "
              f"-> endDate {end}  (was perKwh {cur['perKwh']})")
    for cur, end in extends:
        rate = next(r for r in rates if r.utility == cur["utility"])
        print(f"  > extend {cur['utility']:6} {cur['startDate']}-{cur['endDate']} "
              f"-> endDate {end}  (rate unchanged at {float(cur['perKwh']):.6f}) [{origin(rate)}]")
    for row in adds:
        rate = next(r for r in rates if r.utility == row["utility"])
        print(f"  + add    {row['utility']:6} {row['monthly']} {row['perKwh']} "
              f"{row['startDate']}-{row['endDate']} [{origin(rate)}]")

    failure = _coverage_failure(projected(rows, closes, adds, extends), today)
    if failure:
        raise failure

    if not adds and not extends:
        if ahead:
            print("\nNo updates to apply. Kept the newer CSV row(s) shown above.")
        else:
            print("\nNo change. CSV is current.")
        return 0
    if not a.apply:
        print(f"\n{len(adds)} row(s) to add, {len(extends)} row(s) to extend. "
              "Dry run - rerun with --apply to write.")
        return 2
    # All source/history/coverage validation has completed before writing.
    apply_updates(a.csv, closes, adds, extends)
    failure = _coverage_failure(read_csv(a.csv), today)
    if failure:
        raise failure
    print(f"\nWrote {a.csv}: {len(closes)} closed, {len(adds)} added, "
          f"{len(extends)} extended.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (requests.RequestException, ValueError) as exc:
        print(f"SOURCE ERROR, refusing to write: {exc}", file=sys.stderr)
        raise SystemExit(1)
