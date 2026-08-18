"""
fhir_to_sdv.py  —  FHIR -> Source Data Verification worksheet (MVP)

Reads a FHIR R4 Bundle (e.g. Synthea output or an export from a FHIR server),
extracts clinically relevant data points, and emits a Source Data Verification
(SDV) worksheet in which EVERY value carries the provenance metadata a clinical
research associate needs to verify it against source: the FHIR resource type and
id, the terminology binding (LOINC / SNOMED / RxNorm code), the effective
date/time, the originating source system, and a clickable source reference.

The point is not "AI reads the chart." The point is a deterministic, auditable
bridge from EMR-resident data to a monitorable SDV artifact, with a verification
status column a human owns. No PHI is used — the sample bundle is synthetic.

Dependencies: pandas, openpyxl  (both standard, pip-installable).
Usage:        python fhir_to_sdv.py sample_fhir_bundle.json
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

# --------------------------------------------------------------------------- #
# SDV row schema. Every extractor emits dicts with exactly these keys so the
# worksheet is uniform regardless of which FHIR resource a datum came from.
# --------------------------------------------------------------------------- #
SDV_COLUMNS = [
    "crf_domain",          # eCRF domain (Demographics, Diagnosis, Labs, ...)
    "crf_field",           # target field on the case report form
    "source_value",        # the value as it appears in the EMR
    "code_system",         # terminology system (LOINC / SNOMED / RxNorm)
    "code",                # the code within that system
    "code_display",        # human-readable label for the code
    "effective_datetime",  # when the datum was observed / recorded
    "source_system",       # originating system (Epic, LabCorp feed, ...)
    "fhir_resource_type",  # provenance: resource type
    "fhir_resource_id",    # provenance: resource id
    "source_reference",    # provenance: pointer a monitor can resolve
    "sdv_status",          # Pending Verification | Verified | Discrepancy
    "sdv_note",            # free-text, owned by the CRA
    "flag",                # auto-triage: does this row deserve a closer look?
    "flag_reason",         # why it was flagged (empty when flag is False)
]

DEFAULT_STATUS = "Pending Verification"


# --------------------------------------------------------------------------- #
# Small helpers for pulling fields out of the (deeply nested) FHIR shapes.
# --------------------------------------------------------------------------- #
def first_coding(codeable):
    """Return (system, code, display) from the first coding of a CodeableConcept."""
    if not codeable:
        return ("", "", "")
    codings = codeable.get("coding") or []
    if codings:
        c = codings[0]
        return (c.get("system", ""), c.get("code", ""), c.get("display", ""))
    return ("", "", codeable.get("text", ""))


def display_or_text(codeable):
    """Prefer the free-text label a clinician wrote; fall back to code display."""
    if not codeable:
        return ""
    if codeable.get("text"):
        return codeable["text"]
    _, _, display = first_coding(codeable)
    return display


def source_system_of(resource):
    return (resource.get("meta") or {}).get("source", "UNKNOWN")


def ref_of(entry, resource):
    """A pointer a monitor can resolve: the bundle fullUrl if present, else path."""
    return entry.get("fullUrl") or f"{resource['resourceType']}/{resource.get('id','')}"


def base_row(entry, resource):
    """Provenance fields common to every datum from this resource."""
    return {
        "source_system": source_system_of(resource),
        "fhir_resource_type": resource["resourceType"],
        "fhir_resource_id": resource.get("id", ""),
        "source_reference": ref_of(entry, resource),
        "sdv_status": DEFAULT_STATUS,
        "sdv_note": "",
    }


# --------------------------------------------------------------------------- #
# Extractors: one per resource type. Each yields zero or more SDV rows.
# Adding a new resource type = adding one function and registering it below.
# --------------------------------------------------------------------------- #
def extract_patient(entry, r):
    b = base_row(entry, r)
    name = ""
    if r.get("name"):
        n = r["name"][0]
        name = " ".join(n.get("given", []) + [n.get("family", "")]).strip()
    fields = [
        ("Demographics", "Subject Name", name, "", "", "", ""),
        ("Demographics", "Sex", r.get("gender", ""), "", "", "", ""),
        ("Demographics", "Date of Birth", r.get("birthDate", ""), "", "", "", r.get("birthDate", "")),
    ]
    ident = (r.get("identifier") or [{}])[0]
    if ident:
        fields.append(("Demographics", "Medical Record Number",
                       ident.get("value", ""), ident.get("system", ""), "", "MRN", ""))
    for domain, field, val, sys_, code, disp, eff in fields:
        yield {**b, "crf_domain": domain, "crf_field": field, "source_value": val,
               "code_system": sys_, "code": code, "code_display": disp,
               "effective_datetime": eff}


def extract_condition(entry, r):
    b = base_row(entry, r)
    sys_, code, disp = first_coding(r.get("code"))
    yield {**b, "crf_domain": "Diagnosis", "crf_field": "Reported Condition",
           "source_value": display_or_text(r.get("code")),
           "code_system": sys_, "code": code, "code_display": disp,
           "effective_datetime": r.get("onsetDateTime") or r.get("recordedDate", "")}


def extract_observation(entry, r):
    b = base_row(entry, r)
    sys_, code, disp = first_coding(r.get("code"))
    # Domain split: vital-signs vs laboratory drives which eCRF page it lands on.
    cat = ""
    for c in (r.get("category") or []):
        _, cat_code, _ = first_coding(c)
        cat = cat_code or cat
    domain = {"vital-signs": "Vital Signs", "laboratory": "Laboratory"}.get(cat, "Observation")

    value = ""
    if "valueQuantity" in r:
        vq = r["valueQuantity"]
        value = f'{vq.get("value","")} {vq.get("unit","")}'.strip()
    elif "valueString" in r:
        value = r["valueString"]
    elif "valueCodeableConcept" in r:
        value = display_or_text(r["valueCodeableConcept"])

    yield {**b, "crf_domain": domain, "crf_field": disp or "Observation",
           "source_value": value, "code_system": sys_, "code": code,
           "code_display": disp, "effective_datetime": r.get("effectiveDateTime", "")}


def extract_medication_request(entry, r):
    b = base_row(entry, r)
    mcc = r.get("medicationCodeableConcept")
    sys_, code, disp = first_coding(mcc)
    yield {**b, "crf_domain": "Concomitant Medications", "crf_field": "Medication",
           "source_value": display_or_text(mcc),
           "code_system": sys_, "code": code, "code_display": disp,
           "effective_datetime": r.get("authoredOn", "")}


def extract_procedure(entry, r):
    b = base_row(entry, r)
    sys_, code, disp = first_coding(r.get("code"))
    yield {**b, "crf_domain": "Procedures", "crf_field": "Procedure",
           "source_value": display_or_text(r.get("code")),
           "code_system": sys_, "code": code, "code_display": disp,
           "effective_datetime": r.get("performedDateTime", "")}


def extract_encounter(entry, r):
    b = base_row(entry, r)
    period = r.get("period") or {}
    yield {**b, "crf_domain": "Visit", "crf_field": "Encounter",
           "source_value": display_or_text(r.get("type", [{}])[0]) if r.get("type") else r.get("status", ""),
           "code_system": "", "code": "", "code_display": r.get("status", ""),
           "effective_datetime": period.get("start", "")}


EXTRACTORS = {
    "Patient": extract_patient,
    "Condition": extract_condition,
    "Observation": extract_observation,
    "MedicationRequest": extract_medication_request,
    "Procedure": extract_procedure,
    "Encounter": extract_encounter,
}


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #
def build_sdv_rows(bundle):
    rows = []
    for entry in bundle.get("entry", []):
        resource = entry.get("resource") or {}
        rtype = resource.get("resourceType")
        extractor = EXTRACTORS.get(rtype)
        if not extractor:
            continue
        rows.extend(list(extractor(entry, resource)))
    return rows


def write_outputs(df, out_dir):
    out_dir = Path(out_dir)
    csv_path = out_dir / "sdv_worksheet.csv"
    xlsx_path = out_dir / "sdv_worksheet.xlsx"
    html_path = out_dir / "sdv_report.html"

    df.to_csv(csv_path, index=False)

    # Excel with a frozen header row and sensible column widths.
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as xw:
        df.to_excel(xw, index=False, sheet_name="SDV Worksheet")
        ws = xw.sheets["SDV Worksheet"]
        ws.freeze_panes = "A2"
        widths = {"A": 22, "B": 24, "C": 40, "D": 34, "E": 12, "F": 34,
                  "G": 22, "H": 20, "I": 20, "J": 18, "K": 34, "L": 20, "M": 24, "N": 8, "O": 60}
        for col, w in widths.items():
            ws.column_dimensions[col].width = w

    # Lightweight human-readable audit report.
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    n = len(df)
    domains = df["crf_domain"].value_counts().to_dict()
    systems = df["source_system"].value_counts().to_dict()
    n_flagged = int(df["flag"].sum()) if "flag" in df.columns else 0
    table_html = df.to_html(index=False, escape=True, border=0)
    html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>Source Data Verification Worksheet</title>
<style>
 body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:32px;color:#1a1a1a;}}
 h1{{font-size:20px;margin-bottom:2px;}} .sub{{color:#666;font-size:13px;margin-bottom:20px;}}
 .meta{{display:flex;gap:32px;margin:16px 0 24px;flex-wrap:wrap;}}
 .card{{background:#f6f7f9;border:1px solid #e3e6ea;border-radius:8px;padding:12px 16px;font-size:13px;}}
 .card b{{display:block;font-size:22px;margin-bottom:2px;}}
 table{{border-collapse:collapse;font-size:12px;width:100%;}}
 th{{background:#12263a;color:#fff;text-align:left;padding:6px 8px;position:sticky;top:0;}}
 td{{padding:5px 8px;border-bottom:1px solid #eee;vertical-align:top;}}
 tr:nth-child(even){{background:#fafbfc;}}
</style></head><body>
<h1>Source Data Verification Worksheet (auto-generated)</h1>
<div class="sub">Generated {generated} &nbsp;|&nbsp; MVP — synthetic data only, no PHI</div>
<div class="meta">
 <div class="card"><b>{n}</b>data points extracted</div>
 <div class="card"><b>{len(domains)}</b>eCRF domains</div>
 <div class="card"><b>{len(systems)}</b>source systems</div>
 <div class="card"><b>{n_flagged}</b>auto-flagged for review</div>
</div>
<p style="font-size:13px;color:#444;">Each row below is traceable to an EMR-resident FHIR
resource with a terminology binding and a source pointer. The <b>sdv_status</b> column is
owned by the monitor; nothing is marked verified automatically.</p>
{table_html}
</body></html>"""
    html_path.write_text(html, encoding="utf-8")
    return csv_path, xlsx_path, html_path


def patient_sex_of(bundle):
    """Patient.gender from the bundle, needed by the sex-specific-test rule."""
    for e in bundle.get("entry", []):
        res = e.get("resource") or {}
        if res.get("resourceType") == "Patient":
            return res.get("gender")
    return None


def _counts(series):
    """value_counts as plain Python ints, so the console output stays readable."""
    return {k: int(v) for k, v in series.value_counts().items()}


def main():
    bundle_path = sys.argv[1] if len(sys.argv) > 1 else "sample_fhir_bundle.json"
    out_dir = Path(bundle_path).resolve().parent
    bundle = json.loads(Path(bundle_path).read_text(encoding="utf-8"))

    rows = build_sdv_rows(bundle)

    # Triage pass: annotate rows that deserve a monitor's attention, with a reason.
    # Imported lazily so the extractor stays usable on its own.
    from discrepancy_flags import flag_discrepancies
    rows = flag_discrepancies(rows, patient_sex=patient_sex_of(bundle))

    df = pd.DataFrame(rows, columns=SDV_COLUMNS)

    csv_path, xlsx_path, html_path = write_outputs(df, out_dir)

    print(f"Parsed bundle : {bundle_path}")
    print(f"Resources seen: {sum(1 for e in bundle.get('entry', []) if e.get('resource'))}")
    print(f"SDV rows built: {len(df)}")
    print(f"Domains       : {_counts(df['crf_domain'])}")
    print(f"Source systems: {_counts(df['source_system'])}")
    print(f"Auto-flagged  : {int(df['flag'].sum())} row(s) for CRA review")
    for _, r in df[df["flag"]].iterrows():
        print(f"  - {r['crf_domain']}/{r['crf_field']} = {r['source_value']}  ->  {r['flag_reason']}")
    print("Wrote:")
    for p in (csv_path, xlsx_path, html_path):
        print(f"  - {p}")


if __name__ == "__main__":
    main()
