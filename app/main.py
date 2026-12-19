from __future__ import annotations

import json
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Annotated, List

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .extractor import build_case
from .pdf_fill import fill_pdf, stamp_signatures, tfp_field_map, tfp_signature_plan
from .insurer_fill import generate_insurer_forms
from .manulife_gio import ManulifeTemplateError, read_bi_terms
from .settings import PROJECT_ROOT, TEMPLATE_DIR, UPLOADS_DIR, OUTPUTS_DIR

app = FastAPI(title="MWM Ai TFP Form Filler")
app.mount("/static", StaticFiles(directory=str(PROJECT_ROOT / "app" / "static")), name="static")
templates = Jinja2Templates(directory=str(PROJECT_ROOT / "app" / "templates"))

FWD_ONLINE_SUBMISSION_URL = "https://cusso.fwd.com.sg/u/login/identifier?state=hKFo2SA1dEV0U1RZVEc0QnpMUEx4RHlkN0ZVMi1SZl8xRTI0dqFur3VuaXZlcnNhbC1sb2dpbqN0aWTZIGpraEN5MTkxakNnWFl3NUhVYm1jM2p4YksybmExWHhvo2NpZNkgV3FnVzRQTWZmNHJRblJJN3pwQUV2cXVtakNQQnVoMnk"


def safe_name(name: str) -> str:
    import re
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")
    return s[:120] or "file"


async def save_upload(upload: UploadFile | None, dest: Path) -> Path | None:
    if upload is None or not upload.filename:
        return None
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / safe_name(upload.filename)
    with open(path, "wb") as f:
        shutil.copyfileobj(upload.file, f)
    return path


def _augment_needs_attention_with_runtime(
    data: dict,
    client_sig_path: Path | None,
    fa_sig_path: Path | None,
    signature_plan: dict | None = None,
) -> dict:
    """Add runtime signature checks to Needs Attention.

    Uploaded client/FA signatures are stamped on all applicable TFP signature
    fields even when other declarations are incomplete. Those incomplete items
    remain listed separately for the adviser to complete in the editable TFP.
    """
    review = data.get("needs_attention") if isinstance(data.get("needs_attention"), dict) else {}
    groups = {
        "action_required": list(review.get("action_required") or []),
        "please_review": list(review.get("please_review") or []),
        "checked": list(review.get("checked") or []),
    }

    def add(group: str, code: str, label: str, detail: str, page: str):
        if any(item.get("code") == code for items in groups.values() for item in items if isinstance(item, dict)):
            return
        groups[group].append({
            "code": code, "label": label,
            "status": "PASS" if group == "checked" else "REVIEW",
            "detail": detail, "page": page, "level": group,
        })

    plan = signature_plan or tfp_signature_plan(data)
    client_apply = plan.get("client_apply", [])
    fa_apply = plan.get("fa_apply", [])

    if client_sig_path and client_sig_path.exists():
        pages = ", ".join(dict.fromkeys(item.get("page", "") for item in client_apply if item.get("page")))
        add(
            "checked", "client_signature_applied", "Client signature",
            f"Client signature image is stamped on all applicable client signature fields: {pages}. Any incomplete declarations remain listed above for adviser completion in the editable TFP.",
            pages,
        )
    else:
        pages = ", ".join(dict.fromkeys(item.get("page", "") for item in client_apply if item.get("page")))
        add("action_required", "client_signature_upload", "Client signature missing", "No client signature image was uploaded. Applicable client signature fields remain blank.", pages or "Applicable TFP pages")

    if fa_sig_path and fa_sig_path.exists():
        pages = ", ".join(dict.fromkeys(item.get("page", "") for item in fa_apply if item.get("page")))
        add(
            "checked", "fa_signature_applied", "FA signature",
            f"FA signature image is stamped on all applicable FA Representative signature fields: {pages}. Any incomplete declarations remain listed above for adviser completion in the editable TFP.",
            pages,
        )
    else:
        pages = ", ".join(dict.fromkeys(item.get("page", "") for item in fa_apply if item.get("page")))
        add("action_required", "fa_signature_upload", "FA signature missing", "No FA signature image was uploaded. Applicable FA Representative signature fields remain blank.", pages or "Pages 18 & 20")

    if data.get("is_joint_case"):
        add("action_required", "joint_signature", "Joint-client signature", "Joint case detected. The first client's signature is not copied into joint-client signature boxes; obtain the joint client's own signature where applicable.", "Pages 8, 15/16, 17 & 18")

    groups["counts"] = {k: len(groups[k]) for k in ("action_required", "please_review", "checked")}
    data["needs_attention"] = groups
    return groups


_ACTION_DISPLAY_SECTIONS = [
    ("fa_authorisation", "Page 3 — FA authorisation", {"fa_authorisation"},
     "Confirm the FA Representative's applicable product-authorisation category."),
    ("client_profile", "Pages 4–5 — Client profile & priorities", {"selected_client", "priorities"},
     "Confirm Selected Client status and the client's actual Page-5 personal priorities."),
    ("portfolio_health", "Pages 6–7 — Dependants, portfolios & health", {"dependants", "insurance_portfolio", "investment_portfolio", "health_declaration"},
     "Confirm dependant inclusion, existing insurance/investment portfolio choices and the Page-7 health declaration."),
    ("financial_profile", "Pages 8, 18 & 19 — Financial profile & affordability", {"cashflow", "assets_liabilities", "budget", "funding_source", "affordability_basis", "supervisor_affordability", "supervisor_concentration", "affordability_ack"},
     "Complete or confirm cash flow, assets/liabilities, transaction source of funds and the affordability/concentration basis. Do not assume zero liabilities or substitute the client's general source of income."),
    ("fna", "Page 9 — Financial Needs Analysis", {"fna"},
     "Complete any missing FNA inputs needed to reconcile the client's target, existing resources and amount to plan for."),
    ("investment_suitability", "Pages 10, 13–14 — Investment suitability", {"risk_profile", "time_horizon", "asset_class", "fund_risk", "lower_risk_rationale", "risk_ack", "factsheet", "objective", "expected_return"},
     "Confirm the client's risk profile and time horizon, plus applicable fund factsheet/asset-class/risk information, objective and expected return. Do not copy unsupported values from a reference case."),
    ("cka", "Pages 11–12 — CKA", {"cka", "joint_cka"},
     "Complete the qualifying CKA criteria, outcome and acknowledgement path; complete a separate CKA for another relevant client/account holder where applicable."),
    ("business_trail", "Page 13 — Business Trail", {"business_trail"},
     "Complete client source, prospecting method, advisory-session location and Face-to-Face/Non-Face-to-Face details."),
    ("disclosure_aml", "Pages 15–17 — Disclosure & AML", {"disclosure_route", "disclosure_ack", "aml_declarations"},
     "Complete the applicable disclosure acknowledgement and the Page-17 payer, source-of-funds, sole-interest and political-exposure declarations."),
    ("signatures", "Signatures", {"client_signature_upload", "fa_signature_upload", "joint_signature"},
     "Complete any missing client, FA or joint-client signature requirements."),
]


def _needs_attention_for_display(review: dict) -> dict:
    """Group low-level compliance checks into adviser-friendly action areas.

    The extraction audit keeps every individual check.  Only the result-page
    presentation is condensed so advisers see a short, useful list instead of
    twenty-plus repetitive cards.
    """
    if not isinstance(review, dict):
        return {"action_required": [], "please_review": [], "checked": [], "counts": {"action_required": 0, "please_review": 0, "checked": 0}}

    action_items = [x for x in (review.get("action_required") or []) if isinstance(x, dict)]
    used: set[int] = set()
    grouped: list[dict] = []

    for section_code, label, codes, detail in _ACTION_DISPLAY_SECTIONS:
        matches = [(idx, item) for idx, item in enumerate(action_items) if item.get("code") in codes]
        if not matches:
            continue
        used.update(idx for idx, _ in matches)
        pages: list[str] = []
        for _, item in matches:
            page = str(item.get("page") or "").strip()
            if page and page not in pages:
                pages.append(page)
        grouped.append({
            "code": f"display_{section_code}",
            "label": label,
            "status": "REVIEW",
            "detail": detail,
            "page": "; ".join(pages),
            "level": "action_required",
            "check_count": len(matches),
        })

    # Preserve any future/unmapped checks rather than accidentally hiding them.
    for idx, item in enumerate(action_items):
        if idx not in used:
            grouped.append(dict(item))

    please_review = [dict(x) for x in (review.get("please_review") or []) if isinstance(x, dict)]
    checked = [dict(x) for x in (review.get("checked") or []) if isinstance(x, dict)]
    return {
        "action_required": grouped,
        "please_review": please_review,
        "checked": checked,
        "counts": {
            "action_required": len(grouped),
            "please_review": len(please_review),
            "checked": len(checked),
        },
        "raw_counts": dict(review.get("counts") or {}),
    }


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html", context={})


@app.post("/generate", response_class=HTMLResponse)
async def generate(
    request: Request,
    adviser_email: Annotated[str, Form()],
    product_type: Annotated[str, Form()],
    expected_retirement_income: Annotated[str, Form()] = "",
    nric_file: Annotated[UploadFile, File()] = None,
    bi_file: Annotated[UploadFile, File()] = None,
    fa_signature: Annotated[UploadFile | None, File()] = None,
    client_signature: Annotated[UploadFile | None, File()] = None,
    other_documents: Annotated[List[UploadFile] | None, File()] = None,
):
    job_id = uuid.uuid4().hex[:12]
    job_dir = OUTPUTS_DIR / job_id
    upload_dir = UPLOADS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    upload_dir.mkdir(parents=True, exist_ok=True)

    docs: list[Path] = []
    bi_path = None
    for up in [nric_file, bi_file]:
        p = await save_upload(up, upload_dir)
        if p:
            docs.append(p)
            if up is bi_file:
                bi_path = p
    if other_documents:
        for up in other_documents:
            p = await save_upload(up, upload_dir)
            if p: docs.append(p)
    fa_sig_path = await save_upload(fa_signature, upload_dir)
    client_sig_path = await save_upload(client_signature, upload_dir)

    data = build_case(docs, adviser_email, product_type, expected_retirement_income)
    if product_type.strip().lower() == "manulife" and bi_path:
        data["manulife_gio_bi_terms"] = read_bi_terms(bi_path)
    signature_plan = tfp_signature_plan(data)
    needs_attention = _augment_needs_attention_with_runtime(data, client_sig_path, fa_sig_path, signature_plan)
    client = safe_name(data.get("client_name", "client"))

    # 1. TFP
    tfp_fields, tfp_checks = tfp_field_map(
        data, product_type, signature_plan=signature_plan,
        client_signature_uploaded=bool(client_sig_path and client_sig_path.exists()),
        fa_signature_uploaded=bool(fa_sig_path and fa_sig_path.exists()),
    )
    tfp_tmp = job_dir / f"{client}_TFP_fields.pdf"
    tfp_out = job_dir / f"{client}_Completed_TFP.pdf"
    fill_pdf(TEMPLATE_DIR / "blank_tfp.pdf", tfp_tmp, tfp_fields, tfp_checks)
    stamp_signatures(tfp_tmp, tfp_out, client_sig_path, fa_sig_path, kind="tfp", data=data, signature_plan=signature_plan)
    try: tfp_tmp.unlink()
    except Exception: pass

    # Output package: completed editable TFP plus product-specific insurer documents.
    # Manulife generates TFP + Manulife GIO Application + Manulife NFTF.
    # FWD generates TFP only, plus an on-screen/link notice to complete FWD submission online.
    # HSBC generates TFP + HSBC GIO Application + Customer Acknowledgement + E-Signing Consent + HSBC NFTF.
    try:
        insurer_outputs = generate_insurer_forms(product_type, data, job_dir, client, client_sig_path, fa_sig_path)
    except ManulifeTemplateError as error:
        return HTMLResponse(str(error), status_code=503)
    outputs = [tfp_out] + insurer_outputs

    notice_outputs: list[Path] = []
    fwd_prompt = None
    if product_type.strip().lower() == "fwd":
        fwd_prompt = {
            "title": "FWD online submission required",
            "message": "For FWD cases, this tool generates the completed TFP only. Please proceed to the FWD online platform to complete the GIO / application submission.",
            "url": FWD_ONLINE_SUBMISSION_URL,
        }
        notice = job_dir / f"{client}_FWD_Online_Submission_Link.txt"
        notice.write_text(
            "FWD online submission required\n\n"
            "This tool has generated the completed TFP for the FWD case.\n"
            "Please proceed to the FWD online platform to complete the GIO / application submission:\n"
            f"{FWD_ONLINE_SUBMISSION_URL}\n",
            encoding="utf-8",
        )
        notice_outputs.append(notice)

    audit = job_dir / f"{client}_extraction_audit.json"
    audit.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    zip_path = job_dir / f"{client}_TFP_and_Insurer_Output_Package.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in outputs + notice_outputs:
            z.write(p, p.name)

    return templates.TemplateResponse(request=request, name="result.html", context={
        "job_id": job_id,
        "client": data.get("client_name", "Client"),
        "product_type": product_type,
        "outputs": [(p.name, f"/download/{job_id}/{p.name}") for p in outputs if p.suffix.lower() == ".pdf"],
        "notice_outputs": [(p.name, f"/download/{job_id}/{p.name}") for p in notice_outputs],
        "fwd_prompt": fwd_prompt,
        "audit_url": f"/download/{job_id}/{audit.name}",
        "zip_url": f"/download/{job_id}/{zip_path.name}",
        "data": data,
        "needs_attention": _needs_attention_for_display(needs_attention),
    })


@app.get("/download/{job_id}/{filename}")
async def download(job_id: str, filename: str):
    path = OUTPUTS_DIR / safe_name(job_id) / safe_name(filename)
    if not path.exists():
        return HTMLResponse("File not found", status_code=404)
    return FileResponse(path, filename=path.name)


# Ephemeral sandbox startup probe only. Never merge this branch.
@app.on_event("startup")
async def synthetic_luna_migration_probe():
    import io
    import re
    import zipfile
    import httpx
    from PIL import Image, ImageDraw, ImageFont
    from pypdf import PdfReader
    from reportlab.pdfgen import canvas
    from unittest.mock import patch
    from . import extractor

    def image_bytes(blank=False):
        im = Image.new("RGB", (1000, 625), "white")
        d = ImageDraw.Draw(im)
        lines = ["SYNTHETIC QA FIXTURE. NOT A REAL DOCUMENT."] if blank else [
            "SYNTHETIC QA FIXTURE. NOT A REAL DOCUMENT.", "Name: DEMO VISION FIXTURE",
            "NRIC: S0000000J", "Date of Birth: 12/03/1984",
        ]
        for i, line in enumerate(lines):
            d.text((30, 40 + 100 * i), line, fill="black", font=ImageFont.load_default(size=38))
        f = io.BytesIO()
        im.save(f, format="PNG")
        return f.getvalue()

    phase = "bootstrap"
    try:
        b = io.BytesIO()
        pdf = canvas.Canvas(b)
        for i, line in enumerate(["MANULIFE SYNTHETIC BENEFITS ILLUSTRATION",
                                  "Prepared for Demo Vision Fixture", "Currency: SGD",
                                  "Premium Frequency: Annual", "Annual Premium: S$12,345.00"]):
            pdf.drawString(36, 800 - i * 25, line)
        pdf.save()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost", timeout=100) as cli:
            for blank in (False, True):
                phase = "blank-request" if blank else "vision-request"
                with patch.object(extractor, "local_ocr_id", return_value=""), patch.object(
                    extractor, "openai_vision_extract_id", wraps=extractor.openai_vision_extract_id
                ) as vision:
                    response = await cli.post("/generate", data={"adviser_email": "qa@example.invalid", "product_type": "Manulife"},
                                              files={"nric_file": ("qa.png", image_bytes(blank), "image/png"),
                                                     "bi_file": ("qa-bi.pdf", b.getvalue(), "application/pdf")})
                    assert vision.call_count == 1, "expected vision fallback"
                phase += "-status-" + str(response.status_code)
                assert response.status_code == 200
                links = re.findall(r'href="([^"]+\.zip)"', response.text)
                assert len(links) == 1, "expected one bundle"
                download = await cli.get(links[0])
                assert download.status_code == 200
                z = zipfile.ZipFile(io.BytesIO(download.content))
                assert len(z.namelist()) == 3
                readers = [PdfReader(io.BytesIO(z.read(n))) for n in z.namelist()]
                gio, = [r for r in readers if len(r.pages) == 19]
                assert gio.get_fields(), "application editable"
                vals = " ".join(str(f.get("/V", "")) for f in gio.get_fields().values())
                if blank:
                    phase = "blank-field-check"
                    assert not re.search(r"[STFG][0-9]{7}[A-Z]", vals), "blank output fabricated ID"
                else:
                    phase = "vision-field-check"
                    assert "S0000000J" in vals, "vision ID was not populated"
                    assert re.search(r"12\s+MAR\s+1984", vals, re.I), "vision DOB was not populated"
                    phase = "premium-field-check"
                    assert "12345" in vals.replace(",", ""), "premium was not populated"
        print("LUNA_SYNTHETIC_PROBE PASS: real API vision, blank ID guard, editable Manulife v1126, premium, and ZIP", flush=True)
    except Exception as exc:
        print(f"LUNA_SYNTHETIC_PROBE FAIL: {phase} ({type(exc).__name__})", flush=True)
