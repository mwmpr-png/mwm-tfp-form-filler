# MWM Ai TFP Form Filler

FastAPI app for generating a completed editable TFP PDF from uploaded NRIC/ID, Benefits Illustration and supporting documents.

## Webpage fields
- Adviser Email *
- Product Type *
- NRIC / ID *
- Benefits Illustration *
- Client's expected Retirement Income (Yearly) with S$ prefix
- FA Signature
- Client Signature
- Any other documents

`*` denotes compulsory field.

## Output
- Completed editable TFP PDF only
- ZIP package containing the completed TFP
- Extraction audit JSON for internal checking

## Internal use
This form filler is intended strictly for use within Massive Wealth Management (MWM) and should not be shared outside the team.

## Railway start command

```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

## Variables

```text
OPENAI_API_KEY=optional for future vision/AI extraction improvements
OPENAI_MODEL=gpt-4.1-mini
```

## Notes
This v1 uses deterministic extraction from PDFs/form fields where available and leaves uncertain fields editable/blank rather than inventing them.

### Manulife GIO application v1126
Manulife's output package uses the editable 19-page v1126 application; the TFP
and NFTF templates are unchanged. FWD and HSBC use their existing workflows.
Install the original blank insurer PDF at
`templates/manulife_gio_application_v1126.pdf`, or set
`MANULIFE_GIO_TEMPLATE_PATH` to its absolute path. Provision the PDF through a
private deployment channel; do not commit the insurer PDF or completed cases
to the public repository. The checksum is pinned in `app/manulife_gio.py`. A
missing or different form is reported instead of silently producing the prior
revision. Client-specific declarations and unsourced choices remain editable
and must be confirmed before submission.

For deployments without a private mounted file, set
`MANULIFE_GIO_V1126_PARTS` to the count of chunks and
`MANULIFE_GIO_V1126_01`, `_02`, etc. to the ordered chunks of a single
base64-encoded gzip stream of the original blank. Keep these scoped to the
Form Filler service. An explicit path takes precedence.
