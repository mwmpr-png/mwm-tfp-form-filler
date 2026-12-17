from __future__ import annotations

import base64
import gzip
import io
import os
import re
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pypdf import PdfReader

from app import main
from app.manulife_gio import ManulifeTemplateError, TEMPLATE_DIR, TEMPLATE_NAME, _choices, _template_bytes, read_bi_terms

DATA = {
    "adviser_name": "Test Adviser", "fa_source_code": "QA001",
    "client_name": "Test Applicant", "nric": "S0000000A",
    "nationality": "SINGAPORE CITIZEN", "birthplace": "Singapore",
    "dob": "14/02/1990", "gender": "Female", "marital_status": "Married",
    "residential_address": "10 Example Road Singapore 123456", "postal": "123456",
    "mobile": "80000001", "client_email": "example@example.net",
    "occupation": "Test Role", "plan_name": "Manulife InvestReady (III)",
    "policy_term": "Up to age 99", "premium_term": "10", "mip": "10 years",
    "premium": "12,000.00", "currency": "SGD", "premium_frequency": "Annual",
    "fund_code": "QA001", "fund_name": "Example Fund", "fund_allocation": "100",
    "product_type": "manulife",
}


class ManulifeGioTests(unittest.TestCase):
    def test_no_unsourced_choices_and_explicit_pr(self):
        fields, checks = _choices({"nationality": "Singapore PR", "gender": "Male"})
        self.assertIn("Check Box63", checks)
        self.assertIn("Check Box105", checks)
        self.assertNotIn("Citizenship", fields)
        for key in ("Check Box61", "Check Box16", "Check Box2721", "Electronic Transfer_2",
                    "Annually", "undefined_22", "Option 2 PayNow registered with Singapore NRIC  FIN"):
            self.assertNotIn(key, checks)
        for key in ("Age Last Birthday", "Plan Name", "undefined_19", "SIGN_LI", "Text115",
                    "Term  Premium Duration", "Minimum Commitment Period"):
            self.assertNotIn(key, fields)

    def test_separate_bi_columns_and_annual_amount(self):
        with TemporaryDirectory() as td:
            p = Path(td) / "bi.pdf"
            with fitz.open() as d:
                d.new_page().insert_text((30, 40), "Manulife\nTotal Premium\n: $1,200.50\n"
                    "Premium Frequency\n: Annually\nCurrency\n: SGD\nPremium Summary\n"
                    "Manulife InvestReady (III) sample (TEST01)\nUp to age 99\n32\n-\n1,200.50")
                d.save(p)
            terms = read_bi_terms(p)
            self.assertEqual(terms["premium_term"], "32")
            f, _ = _choices(DATA | terms)
            self.assertEqual(f["undefined_19"], "1,200.50")
            self.assertNotIn("undefined_19", _choices(DATA | {"premium_frequency": "Monthly"})[0])

    def test_missing_or_unverified_file_is_rejected(self):
        with TemporaryDirectory() as td:
            for p in (Path(td) / "missing.pdf", Path(td) / "unverified.pdf"):
                if p.name == "unverified.pdf":
                    p.write_bytes(b"invalid")
                with patch.dict(os.environ, {"MANULIFE_GIO_TEMPLATE_PATH": str(p)}):
                    with self.assertRaises(ManulifeTemplateError):
                        _template_bytes()

    @unittest.skipUnless((TEMPLATE_DIR / TEMPLATE_NAME).is_file(), "private v1126 blank not present")
    def test_private_asset_round_trip_and_missing_chunk(self):
        raw = (TEMPLATE_DIR / TEMPLATE_NAME).read_bytes()
        encoded = base64.b64encode(gzip.compress(raw)).decode()
        parts = [encoded[i:i + 30000] for i in range(0, len(encoded), 30000)]
        env = {"MANULIFE_GIO_V1126_PARTS": str(len(parts))}
        env.update({f"MANULIFE_GIO_V1126_{i:02d}": v for i, v in enumerate(parts, 1)})
        with patch.dict(os.environ, env):
            self.assertEqual(_template_bytes(), raw)
            os.environ.pop("MANULIFE_GIO_V1126_01")
            with self.assertRaises(ManulifeTemplateError):
                _template_bytes()

    def _upload(self, kind, signed=False):
        with TemporaryDirectory() as td:
            root = Path(td)
            png = Image.new("RGB", (100, 45), "white")
            ImageDraw.Draw(png).line([(12, 35), (25, 9), (38, 33), (62, 18), (90, 23)], fill="black", width=3)
            sig = io.BytesIO()
            png.save(sig, format="PNG")
            files = {}
            if signed:
                files = {"client_signature": ("client.png", sig.getvalue(), "image/png"),
                         "fa_signature": ("adviser.png", sig.getvalue(), "image/png")}
            mock = DATA | {"product_type": kind.lower()}
            with patch.object(main, "OUTPUTS_DIR", root / "out"), patch.object(main, "UPLOADS_DIR", root / "in"), \
                    patch.object(main, "build_case", return_value=mock):
                resp = TestClient(main.app).post("/generate", data={
                    "adviser_email": "qa@example.net", "product_type": kind}, files=files)
                self.assertEqual(resp.status_code, 200, resp.text[:300])
                href = re.search(r'href="([^"]+_TFP_and_Insurer_Output_Package.zip)"', resp.text)
                self.assertIsNotNone(href)
                download = TestClient(main.app).get(href.group(1))
                self.assertEqual(download.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(download.content)) as package:
                    return resp.text, {name: package.read(name) for name in package.namelist()}

    @unittest.skipUnless((TEMPLATE_DIR / TEMPLATE_NAME).is_file(), "private v1126 blank not present")
    def test_generate_and_download_manulife_package(self):
        html, files = self._upload("Manulife", signed=True)
        self.assertIn("Manulife GIO v1126", html)
        self.assertEqual(len(files), 3)
        by_suffix = lambda suffix: next(v for k, v in files.items() if k.endswith(suffix))
        self.assertTrue(by_suffix("_Completed_TFP.pdf").startswith(b"%PDF"))
        self.assertTrue(by_suffix("_Manulife_NFTF.pdf").startswith(b"%PDF"))
        data = by_suffix("_Manulife_GIO_Application.pdf")
        expected = {"Full Name": "TEST APPLICANT", "DOB.A_af_date": "14 FEB 1990",
                    "Mobile No_2": "80000001", "Term  Premium Duration": "UP TO AGE 99 / 10 YEARS",
                    "Fund NameRow1": "Example Fund", "Text11": "TEST ADVISER", "undefined_19": "12,000.00"}
        form = PdfReader(io.BytesIO(data)).get_fields()
        with fitz.open(stream=data) as doc:
            self.assertEqual(len(doc), 19)
            widgets = {w.field_name: w.field_value for p in doc for w in p.widgets() or ()}
            for k, expected_value in expected.items():
                self.assertEqual(widgets[k], expected_value)
                self.assertEqual(form[k].get("/V"), expected_value)
            for k in ("Adult", "Check Box61", "Check Box107", "Annually"):
                self.assertNotIn(widgets[k], ("Off", "", None))
                self.assertNotEqual(form[k].get("/V"), "/Off")
            for k in ("Check Box16", "Check Box2721", "Electronic Transfer_2"):
                self.assertIn(widgets[k], ("Off", "", None))
            self.assertTrue(widgets["SIGN_LI"])
            self.assertTrue(widgets["SIGN_REP"])
            self.assertFalse(widgets["SIGN_PO"])
            self.assertFalse(widgets["SIGN_SLI"])
            blank = fitz.open(TEMPLATE_DIR / TEMPLATE_NAME)
            try:
                self.assertEqual(len(doc[15].get_image_info()) - len(blank[15].get_image_info()), 2)
                self.assertEqual(len(doc[16].get_image_info()) - len(blank[16].get_image_info()), 1)
            finally:
                blank.close()
        if out := os.environ.get("MANULIFE_QA_OUTPUT"):
            Path(out).write_bytes(data)

    def test_generate_fwd_and_hsbc_unchanged(self):
        for product, expected in (("FWD", 2), ("HSBC", 5)):
            with self.subTest(product=product):
                html, files = self._upload(product)
                self.assertNotIn("Manulife GIO v1126", html)
                self.assertEqual(len(files), expected)
                self.assertFalse(any("Manulife" in n for n in files))
