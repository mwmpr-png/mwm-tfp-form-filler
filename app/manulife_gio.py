"""Editable v1126 Manulife GIO application; no other insurer uses this map."""
from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import io
import os
import re
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import fitz

from .extractor import clean, money_number, parse_date_ddmmyyyy
from .pdf_fill import _clean_image, fill_pdf
from .settings import TEMPLATE_DIR

# The insurer's original blank is a private deployment asset, not a Git fixture.
TEMPLATE_SHA256 = "bb5958a6a05594d0c9c740f2d90bfe4189d03bf367f95e00edfccc055a8cae3a"
TEMPLATE_NAME = "manulife_gio_application_v1126.pdf"
FA_FIRM = "PROMISELAND FINANCIAL ADVISORY PTE LTD"
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")


class ManulifeTemplateError(RuntimeError):
    """The new template is missing, mismatched or failed validation."""


def _date(value: Any) -> date | None:
    try:
        return datetime.strptime(parse_date_ddmmyyyy(clean(value)), "%d/%m/%Y").date()
    except (TypeError, ValueError):
        return None


def _form_date(value: date) -> str:
    return f"{value.day:02d} {MONTHS[value.month - 1]} {value.year}"


def read_bi_terms(path: Path) -> dict[str, str]:
    """Read cover-page terms without confusing an application with a PI/BI."""
    default = {"currency": "", "annual_premium": ""}
    try:
        with fitz.open(path) as pdf:
            text = clean(pdf[0].get_text("text")) if len(pdf) and not pdf.needs_pass else ""
    except (ValueError, RuntimeError, OSError):
        return default
    if not re.search(r"manulife", text, re.I) or not re.search(r"premium frequency|premium summary", text, re.I):
        return default

    def read(label: str) -> str:
        m = re.search(r"^" + label + r"[ \t]*:?\s*:?\s*([^\n]+)", text, re.I | re.M)
        return clean(m.group(1)) if m else ""

    currency = read("Currency").upper()
    frequency = read("Premium Frequency")
    annual = read("Annual Premium")
    if not annual and frequency.lower() in {"annual", "annually", "yearly"}:
        annual = read("Total Premium")
    # The sample PI prints the columns as separate lines; only extract an
    # unambiguous product row following the Premium Summary headings.
    row = re.search(
        r"^Manulife InvestReady[^\n]+\n(Up to age \d+)\s*\n(\d+)\s*\n([-\d,.]+)\s*\n[\d,.]+",
        text, re.I | re.M,
    )
    terms = {"currency": currency if currency in {"SGD", "USD"} else "",
             "annual_premium": annual if re.fullmatch(r"(?:S\$|US\$|\$)?[\d,]+(?:\.\d{2})?", annual) else ""}
    if frequency:
        terms["premium_frequency"] = frequency
    if row:
        terms.update({"policy_term": row.group(1), "premium_term": row.group(2)})
        if row.group(3) != "-":
            terms["sum_insured"] = row.group(3)
    return terms


def _choices(data: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    def get(key: str) -> str:
        return clean(data.get(key))

    dob = _date(data.get("dob"))
    today = date.today()
    age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day)) if dob else None
    if age is None and get("age_last_birthday").isdigit():
        age = int(get("age_last_birthday"))
    if age is not None and not 0 <= age <= 120:
        age = None
    nationality = get("nationality").upper()
    citizenship = get("citizenship").upper()
    singaporean = nationality in {"SINGAPORE", "SINGAPOREAN", "SINGAPORE CITIZEN"}
    permanent_resident = nationality in {"SINGAPORE PR", "SINGAPORE PERMANENT RESIDENT"}
    # Citizenship on its own is not evidence of Singapore immigration status.
    if not citizenship and not permanent_resident:
        citizenship = "SINGAPORE" if singaporean else nationality
    currency = {"SGD": "SGD", "S$": "SGD", "USD": "USD", "US$": "USD"}.get(get("currency").upper())
    frequency = {
        "annual": "Annually", "annually": "Annually", "yearly": "Annually",
        "monthly": "Monthly", "quarterly": "Quarterly",
        "half-yearly": "HalfYearly", "half yearly": "HalfYearly",
        "semi-annual": "HalfYearly", "semi annual": "HalfYearly", "semi-annually": "HalfYearly",
        "semi annually": "HalfYearly", "half-yearly mode": "HalfYearly",
    }.get(get("premium_frequency").lower())
    period = get("premium_term")
    if period.isdigit():
        period = f"{period} YEARS" if period != "1" else "1 YEAR"
    duration = " / ".join(v for v in (get("policy_term"), period) if v)
    premium = money_number(get("annual_premium")) if "annual_premium" in data else (
        money_number(get("premium")) if frequency == "Annually" else 0
    )
    insured = money_number(get("sum_insured"))
    address = get("residential_address")
    postal = get("postal")
    country = get("residential_country").upper()
    if not country and re.search(r"\bSINGAPORE\s*\d{6}\s*$", address, flags=re.I):
        country = "SINGAPORE"

    fields = {
        "Representatives Name 1": get("adviser_name").upper(),
        "Representatives Code 1": get("fa_source_code").upper(),
        "Representatives Branch": FA_FIRM,
        "Full Name": get("client_name").upper(),
        "Citizenship": citizenship,
        "NRIC  Passport": get("nric").upper(),
        "Country of Birth": get("birthplace").upper(),
        "Age Last Birthday": str(age) if age is not None else "",
        "DOB.A_af_date": _form_date(dob) if dob else "",
        "is no residential address in the identification document 1": address.upper(),
        "Country": country,
        "Postal Code": postal,
        "Mobile No_2": get("mobile"),
        "Email Address": get("client_email"),
        "Occupation": get("occupation").upper(),
        "14 Net Worth": get("net_worth"),
        "Plan Name": get("plan_name").upper(),
        "Term  Premium Duration": duration.upper(),
        "Minimum Commitment Period": (get("minimum_commitment_period") or
                                      (get("mip") if "INVESTREADY" in get("plan_name").upper() else "")).upper(),
        "Sum Insured  Monthly Benefit_1": f"{insured:,.2f}" if insured > 0 else "",
        "undefined_19": f"{premium:,.2f}" if premium > 0 else "",
        "Fund CodeRow1": get("fund_code"),
        "Fund NameRow1": get("fund_name"),
        "Text115": get("fund_allocation") if get("fund_code") or get("fund_name") else "",
        "Text11": get("adviser_name").upper(),
        "Text12": FA_FIRM,
        "Representatives Name": get("adviser_name").upper(),
        "Date": get("fa_source_code").upper(),  # Widget name; printed label: Representative's Code.
        "Representatives Contact No": get("adviser_mobile"),
    }
    employment = get("employment_status").lower()
    if employment in {"full-time", "full time", "part-time", "part time", "employed", "self-employed"}:
        fields.update({"Employer": get("employer").upper(), "Industry": get("industry").upper(),
                       "Current Year S": get("annual_income")})

    selected = ["Check Box5"]
    if age is not None:
        selected.append("Adult" if age >= 16 else "Juvenile age below 16 years")
    if singaporean:
        selected.append("Check Box61")
    elif permanent_resident:
        selected.append("Check Box63")
    gender = {"male": "Check Box105", "female": "Check Box107"}.get(get("gender").lower())
    marital = {"single": "Check Box106", "married": "Check Box108", "divorced": "Check Box109",
               "widowed": "Check Box110"}.get(get("marital_status").lower())
    relationship = {"self": "Check Box101", "spouse": "Check Box102", "parent": "Check Box103"}.get(
        get("owner_relationship").lower()
    )
    selected.extend(v for v in (currency, f"{currency}_3" if currency else None, frequency,
                                gender, marital, relationship) if v)
    # Unlike the old form, don't assume payor, payment method, auto-rebalancing,
    # funding source, tax residence, or any declarations based on one sample case.
    return {k: v for k, v in fields.items() if v}, dict.fromkeys(selected, "On")


def _template_bytes() -> bytes:
    explicit_path = os.environ.get("MANULIFE_GIO_TEMPLATE_PATH")
    encoded_parts = os.environ.get("MANULIFE_GIO_V1126_PARTS")
    try:
        if explicit_path or not encoded_parts:
            raw = Path(explicit_path or TEMPLATE_DIR / TEMPLATE_NAME).read_bytes()
        else:
            count = int(encoded_parts)
            if not 1 <= count <= 40:
                raise ValueError("Invalid part count")
            encoded = "".join(os.environ[f"MANULIFE_GIO_V1126_{i:02d}"] for i in range(1, count + 1))
            with gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(encoded, validate=True))) as compressed:
                raw = compressed.read(1_000_001)
    except (OSError, EOFError, ValueError, KeyError, binascii.Error) as exc:
        raise ManulifeTemplateError(
            "The Manulife v1126 application template is unavailable. The old form was not used."
        ) from exc
    if hashlib.sha256(raw).hexdigest() != TEMPLATE_SHA256:
        raise ManulifeTemplateError("The Manulife v1126 application template did not match the verified blank.")
    return raw


def _set_v1126_checks(pdf: fitz.Document, names: set[str]) -> None:
    # Some v1126 widgets use /On and others /Yes. MuPDF 1.24 coerces the
    # former to /Yes even when that appearance does not exist. Set the
    # existing appearance and the canonical field value together.
    found = set()
    for page in pdf:
        for widget in page.widgets() or ():
            if widget.field_name not in names or widget.field_type_string != "CheckBox":
                continue
            states = [s for s in widget.button_states().get("normal", []) if s != "Off"]
            if len(states) != 1 or states[0] not in {"On", "Yes"}:
                raise ManulifeTemplateError("The Manulife v1126 checkbox layout did not match.")
            value = "/" + states[0]
            kind, parent = pdf.xref_get_key(widget.xref, "Parent")
            field_xref = int(parent.split()[0]) if kind == "xref" else widget.xref
            pdf.xref_set_key(field_xref, "V", value)
            pdf.xref_set_key(widget.xref, "AS", value)
            found.add(widget.field_name)
    if found != names:
        raise ManulifeTemplateError("Expected Manulife v1126 checkbox fields were not found.")


def fill_application(data: dict[str, Any], output: Path, client_sig: Path | None = None,
                     fa_sig: Path | None = None) -> Path:
    source_bytes = _template_bytes()
    fields, checks = _choices(data | (data.get("manulife_gio_bi_terms") or {}))
    client_ok = bool(client_sig and client_sig.is_file())
    fa_ok = bool(fa_sig and fa_sig.is_file())
    # The SIGN_* text widgets are the adjacent DATE boxes, not signature boxes.
    today = date.today()
    if client_ok and "Adult" in checks:
        fields["SIGN_LI"] = _form_date(today)
    if fa_ok:
        fields["SIGN_REP"] = _form_date(today)
        fields.update({"Text300": f"{today.day:02d}", "Text301": MONTHS[today.month - 1],
                       "Text302": str(today.year)})
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="manulife-v1126-", dir=output.parent) as tmp:
        template = Path(tmp) / "blank.pdf"
        template.write_bytes(source_bytes)
        draft = Path(tmp) / "application.pdf"
        fill_pdf(template, draft, fields)
        with fitz.open(draft) as pdf:
            _set_v1126_checks(pdf, set(checks))
            try:
                if client_ok and "SIGN_LI" in fields:
                    pdf[15].insert_image(fitz.Rect(58, 280, 279, 320), filename=str(_clean_image(client_sig)),
                                         keep_proportion=True, overlay=True)
                if fa_ok:
                    image = str(_clean_image(fa_sig))
                    pdf[15].insert_image(fitz.Rect(58, 522, 279, 562), filename=image,
                                         keep_proportion=True, overlay=True)
                    pdf[16].insert_image(fitz.Rect(66, 628, 265, 649), filename=image,
                                         keep_proportion=True, overlay=True)
            except (ValueError, RuntimeError, OSError) as exc:
                raise ManulifeTemplateError("An uploaded signature could not be added to the Manulife application.") from exc
            ready = Path(tmp) / "verified.pdf"
            pdf.save(ready, garbage=4, deflate=True)
        with fitz.open(ready) as pdf:
            written = {w.field_name: w.field_value for p in pdf for w in p.widgets() or ()}
            if len(pdf) != 19 or any(written.get(k) != v for k, v in fields.items()) or any(
                written.get(k) in (None, "", "Off", "/Off", False) for k in checks
            ):
                raise ManulifeTemplateError("The Manulife v1126 application could not be validated.")
        ready.replace(output)
    return output
