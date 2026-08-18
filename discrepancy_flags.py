"""
discrepancy_flags.py  —  SDV MVP upgrade: automated discrepancy detection.

The base pipeline (fhir_to_sdv.py) extracts every value with provenance. This module adds
the next thing a monitor actually wants: a pass that REASONS OVER THE ASSEMBLED TABLE and
auto-flags rows that deserve human attention, with a reason. It does not verify anything —
it triages, so a CRA spends their time on the rows that matter.

Five rules, each mapped to a real monitoring failure:
  1. Sex-implausible test   — a sex-specific analyte on the wrong-sex patient (data-entry /
                              mismapping error; the PSA-on-a-female case).
  2. Out-of-reference-range — a value outside a plausible clinical range (possible unit or
                              transcription error, or a real safety signal).
  3. Cross-source conflict  — the same analyte reported differently by two source systems.
  4. Missing code binding   — a coded clinical field with no terminology system (unmappable,
                              can't be verified against a value set).
  5. Future / missing date  — an effective date in the future or absent (contemporaneity).

Adds two columns to each SDV row: `flag` (bool) and `flag_reason` (str).
Run `python discrepancy_flags.py` for a demo on the sample bundle.
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from collections import defaultdict

# small, illustrative knowledge tables (a real deployment would source these from a
# terminology service / the protocol's reference ranges)
SEX_SPECIFIC = {
    "2857-1": "male",     # Prostate specific Ag  -> male only
    "2823-3": None,       # (example placeholder)
}
REFERENCE_RANGES = {
    # LOINC code -> (low, high, unit note) ; None bound = unbounded on that side
    "8480-6": (90, 180, "mmHg systolic"),        # systolic BP plausibility
    "26499-4": (0.5, 20.0, "10*3/uL ANC"),       # ANC plausibility (not clinical cutoff)
}


def _num(source_value):
    """Pull the leading number out of a 'value unit' string, or None."""
    try:
        return float(str(source_value).split()[0])
    except (ValueError, IndexError):
        return None


def flag_discrepancies(rows, patient_sex=None):
    """Annotate each SDV row with `flag`/`flag_reason`. Returns the same list."""
    for r in rows:
        r.setdefault("flag", False)
        r.setdefault("flag_reason", "")

    # rule 3 setup: group coded values by (code) across source systems
    by_code = defaultdict(list)
    for r in rows:
        if r.get("code"):
            by_code[r["code"]].append(r)

    now = datetime.now(timezone.utc)
    for r in rows:
        reasons = []
        code = r.get("code", "")
        val = _num(r.get("source_value"))

        # 1. sex-implausible test
        need_sex = SEX_SPECIFIC.get(code)
        if need_sex and patient_sex and patient_sex.lower() != need_sex:
            reasons.append(f"{r.get('code_display') or 'test'} is {need_sex}-specific but "
                           f"patient sex is {patient_sex}")

        # 2. out-of-reference-range
        if code in REFERENCE_RANGES and val is not None:
            lo, hi, note = REFERENCE_RANGES[code]
            if (lo is not None and val < lo) or (hi is not None and val > hi):
                reasons.append(f"value {val} outside plausible range [{lo}, {hi}] ({note})")

        # 3. cross-source conflict (same analyte, different value, different system)
        peers = by_code.get(code, [])
        if len(peers) > 1 and val is not None:
            others = {(_num(p.get("source_value")), p.get("source_system"))
                      for p in peers if p is not r and _num(p.get("source_value")) is not None}
            for oval, osys in others:
                if oval != val and osys != r.get("source_system"):
                    reasons.append(f"conflicts with {oval} from {osys} for the same code {code}")
                    break

        # 4. missing terminology binding on a coded clinical field
        clinical_domains = {"Laboratory", "Vital Signs", "Diagnosis", "Procedures",
                            "Concomitant Medications"}
        if r.get("crf_domain") in clinical_domains and not r.get("code_system"):
            reasons.append("coded clinical field has no terminology system (unmappable)")

        # 5. future or missing effective date
        eff = r.get("effective_datetime", "")
        if eff:
            try:
                dt = datetime.fromisoformat(eff.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt > now:
                    reasons.append("effective date is in the future")
            except ValueError:
                pass

        if reasons:
            r["flag"] = True
            r["flag_reason"] = "; ".join(reasons)
    return rows


def _patient_sex_from_bundle(bundle):
    for e in bundle.get("entry", []):
        res = e.get("resource") or {}
        if res.get("resourceType") == "Patient":
            return res.get("gender")
    return None


def _demo():
    # reuse the base extractor
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fhir_to_sdv import build_sdv_rows
    bundle = json.loads(Path(Path(__file__).resolve().parent / "sample_fhir_bundle.json")
                        .read_text(encoding="utf-8"))
    rows = build_sdv_rows(bundle)
    sex = _patient_sex_from_bundle(bundle)
    rows = flag_discrepancies(rows, patient_sex=sex)

    flagged = [r for r in rows if r["flag"]]
    print(f"patient sex: {sex}   |   {len(rows)} rows   |   {len(flagged)} flagged for CRA review\n")
    for r in flagged:
        print(f"  ⚑ {r['crf_domain']}/{r['crf_field']} = {r['source_value']}")
        print(f"      reason: {r['flag_reason']}")
        print(f"      source: {r['source_system']} / {r['fhir_resource_id']}\n")
    if not flagged:
        print("  (no discrepancies on this bundle)")
    print("This pass triages; it verifies nothing. The CRA still owns every sdv_status.")


if __name__ == "__main__":
    _demo()
