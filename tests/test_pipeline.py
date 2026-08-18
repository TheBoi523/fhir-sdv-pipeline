"""
Tests for the FHIR -> SDV pipeline.

These are the assertions that matter for a monitoring artifact: every row carries
provenance, coded clinical values carry a terminology binding, nothing is marked
verified automatically, and each discrepancy rule fires on the case it exists for.

Run:  pytest -q
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fhir_to_sdv import (  # noqa: E402
    SDV_COLUMNS, build_sdv_rows, patient_sex_of, first_coding, display_or_text,
)
from discrepancy_flags import flag_discrepancies  # noqa: E402


@pytest.fixture(scope="module")
def bundle():
    return json.loads((ROOT / "sample_fhir_bundle.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def rows(bundle):
    return build_sdv_rows(bundle)


# --------------------------------------------------------------------------- #
# Schema and provenance
# --------------------------------------------------------------------------- #
def test_every_row_has_the_full_schema(rows):
    for r in rows:
        missing = set(SDV_COLUMNS) - set(r) - {"flag", "flag_reason"}
        assert not missing, f"row missing keys {missing}: {r}"


def test_every_row_is_traceable_to_a_resource(rows):
    """ALCOA+ 'attributable': no orphan values."""
    for r in rows:
        assert r["fhir_resource_type"], r
        assert r["fhir_resource_id"], r
        assert r["source_reference"], r
        assert r["source_system"], r


def test_nothing_is_auto_verified(rows):
    """The human owns verification. A pipeline that self-verifies is the bug."""
    assert all(r["sdv_status"] == "Pending Verification" for r in rows)


def test_coded_observations_carry_a_terminology_binding(rows):
    coded = [r for r in rows if r["crf_domain"] in
             {"Laboratory", "Vital Signs", "Diagnosis", "Procedures",
              "Concomitant Medications"}]
    assert coded, "fixture should contain coded clinical rows"
    for r in coded:
        assert r["code_system"], f"no terminology system on {r['crf_field']}"
        assert r["code"], f"no code on {r['crf_field']}"


def test_expected_domains_and_row_count(rows):
    domains = {r["crf_domain"] for r in rows}
    assert {"Demographics", "Diagnosis", "Laboratory", "Vital Signs",
            "Concomitant Medications", "Procedures", "Visit"} <= domains
    assert len(rows) == 11


def test_unknown_resource_types_are_skipped_not_crashed():
    weird = {"entry": [{"resource": {"resourceType": "NutritionOrder", "id": "x"}}]}
    assert build_sdv_rows(weird) == []


def test_free_text_label_is_preferred_over_code_display(rows):
    """A monitor verifies against what the clinician wrote, not the code label."""
    dx = [r for r in rows if r["crf_domain"] == "Diagnosis"][0]
    assert "Invasive ductal carcinoma" in dx["source_value"]
    assert dx["code_display"] == "Malignant neoplasm of breast"


# --------------------------------------------------------------------------- #
# Helper behaviour
# --------------------------------------------------------------------------- #
def test_first_coding_handles_empty_and_text_only():
    assert first_coding(None) == ("", "", "")
    assert first_coding({"text": "free text"}) == ("", "", "free text")


def test_display_or_text_falls_back_to_coding():
    assert display_or_text({"coding": [{"display": "D"}]}) == "D"
    assert display_or_text({"text": "T", "coding": [{"display": "D"}]}) == "T"


def test_patient_sex_extracted(bundle):
    assert patient_sex_of(bundle) == "female"


# --------------------------------------------------------------------------- #
# Discrepancy rules
# --------------------------------------------------------------------------- #
def test_sex_specific_test_on_wrong_sex_is_flagged(rows, bundle):
    flagged = flag_discrepancies(list(rows), patient_sex=patient_sex_of(bundle))
    psa = [r for r in flagged if r["code"] == "2857-1"]
    assert psa, "fixture should contain the PSA row"
    assert psa[0]["flag"] is True
    assert "male-specific" in psa[0]["flag_reason"]


def test_clean_rows_are_not_flagged(rows, bundle):
    flagged = flag_discrepancies(list(rows), patient_sex=patient_sex_of(bundle))
    sbp = [r for r in flagged if r["code"] == "8480-6"][0]
    assert sbp["flag"] is False, "128 mmHg is in range and should not be flagged"


def test_out_of_range_value_is_flagged():
    row = {"crf_domain": "Vital Signs", "crf_field": "Systolic blood pressure",
           "source_value": "260 mmHg", "code": "8480-6", "code_system": "http://loinc.org",
           "code_display": "Systolic blood pressure", "effective_datetime": "2026-01-01",
           "source_system": "Epic"}
    out = flag_discrepancies([row])[0]
    assert out["flag"] is True
    assert "outside plausible range" in out["flag_reason"]


def test_missing_terminology_binding_is_flagged():
    row = {"crf_domain": "Laboratory", "crf_field": "Mystery analyte",
           "source_value": "5", "code": "", "code_system": "",
           "code_display": "", "effective_datetime": "2026-01-01",
           "source_system": "Epic"}
    out = flag_discrepancies([row])[0]
    assert out["flag"] is True
    assert "no terminology system" in out["flag_reason"]


def test_future_effective_date_is_flagged():
    row = {"crf_domain": "Laboratory", "crf_field": "ANC", "source_value": "2.0",
           "code": "26499-4", "code_system": "http://loinc.org", "code_display": "ANC",
           "effective_datetime": "2099-01-01T00:00:00Z", "source_system": "Epic"}
    out = flag_discrepancies([row])[0]
    assert out["flag"] is True
    assert "future" in out["flag_reason"]


def test_cross_source_conflict_is_flagged():
    common = {"crf_domain": "Laboratory", "crf_field": "ANC", "code": "26499-4",
              "code_system": "http://loinc.org", "code_display": "ANC",
              "effective_datetime": "2026-01-01T00:00:00Z"}
    a = {**common, "source_value": "1.9 10*3/uL", "source_system": "Epic"}
    b = {**common, "source_value": "3.4 10*3/uL", "source_system": "LabCorp"}
    out = flag_discrepancies([a, b])
    assert any("conflicts with" in r["flag_reason"] for r in out)


def test_flagging_is_idempotent(rows, bundle):
    once = flag_discrepancies(list(rows), patient_sex="female")
    twice = flag_discrepancies(once, patient_sex="female")
    assert [r["flag_reason"] for r in once] == [r["flag_reason"] for r in twice]
