# FHIR → Source Data Verification (SDV) worksheet

A deterministic bridge from EMR-resident FHIR R4 data to an **auditable source-data-verification
worksheet**, where every extracted value carries the provenance a clinical research associate
needs to verify it against source — plus an automated pass that **triages** rows likely to
contain data errors.

Built by an oncology CRA who does SDV as part of the job. The design goal was not "AI reads the
chart." It was: produce a monitorable artifact where nothing is verified automatically, every
value is traceable, and the monitor's attention gets pointed at the rows that deserve it.

> **Synthetic data only. No PHI.** The included bundle is fabricated.

---

## What it does

1. **Parses a FHIR R4 Bundle** (Synthea output, a `$everything` export, or a hand-built bundle).
2. **Extracts clinically relevant data points** into a uniform SDV row schema.
3. **Attaches full provenance to every value** — the ALCOA+ "attributable" requirement:
   - terminology binding (LOINC / SNOMED / RxNorm system + code + display)
   - effective date/time
   - originating source system (`meta.source`)
   - FHIR resource type + resource id
   - a resolvable source pointer
   - a `sdv_status` column that **a human owns** — nothing is ever marked Verified by the code
4. **Triages discrepancies** with five rules, each mapped to a real monitoring failure:

   | Rule | Catches |
   |---|---|
   | Sex-implausible test | a sex-specific analyte on the wrong-sex patient (mismapping) |
   | Out-of-reference-range | unit or transcription errors, or a genuine safety signal |
   | Cross-source conflict | the same analyte reported differently by two source feeds |
   | Missing code binding | a coded clinical field with no terminology system (unmappable) |
   | Future / missing date | contemporaneity problems |

5. **Emits three artifacts**: `sdv_worksheet.csv`, `sdv_worksheet.xlsx` (frozen header, sized
   columns), and `sdv_report.html` (a readable audit summary).

---

## Run it

```bash
pip install -r requirements.txt
python fhir_to_sdv.py sample_fhir_bundle.json
```

Actual output on the included bundle:

```
Parsed bundle : sample_fhir_bundle.json
Resources seen: 8
SDV rows built: 11
Domains       : {'Demographics': 4, 'Laboratory': 2, 'Visit': 1, 'Diagnosis': 1, 'Vital Signs': 1, 'Concomitant Medications': 1, 'Procedures': 1}
Source systems: {'Epic-EHR-SANDBOX': 10, 'LabCorp-HL7-FEED': 1}
Auto-flagged  : 1 row(s) for CRA review
  - Laboratory/Prostate specific Ag = 0.4 ng/mL  ->  Prostate specific Ag is male-specific but patient sex is female
```

That flag is the point of the whole triage pass: a **PSA result on a female breast-cancer
patient, arriving from a second source feed** — precisely the cross-system mismapping that SDV
exists to catch, surfaced without a human reading 11 rows to find it.

Sample outputs are committed under [`examples/`](examples/).

Run the discrepancy pass standalone:

```bash
python discrepancy_flags.py
```

Run the tests:

```bash
pytest -q     # 17 passed
```

---

## How it's built

```
fhir_to_sdv.py        parsing, extraction, provenance, output writers
  ├─ SDV_COLUMNS      one uniform row schema for every resource type
  ├─ extract_*()      one function per FHIR resource type
  ├─ EXTRACTORS       registry/dispatch — adding a resource type is ONE function
  └─ write_outputs()  csv / xlsx / html

discrepancy_flags.py  the triage pass — reasons over the assembled table
tests/                17 tests: schema, provenance, and each rule
```

**Adding a FHIR resource type is one function and one registry entry.** That is the only
architectural claim this repo makes, and you can verify it in about 30 seconds of reading.

---

## What it does *not* do

Stated plainly, because an MVP that oversells is worse than one that doesn't exist:

- It does **not** handle messy real-world FHIR — no missing-field defense, profile variance,
  or vendor-specific extensions. The sample bundle is clean.
- It does **not** map to a real EDC field structure (Rave / Veeva). `crf_domain` and
  `crf_field` are plausible, not conformant to any live study build.
- It does **not** validate terminology against a value set. It records the binding; it does
  not confirm the code is in the protocol's expected set.
- The reference ranges and sex-specific mappings are **illustrative constants in the source
  file**, not a terminology service.
- It does **not** verify anything. It triages. Every `sdv_status` is still a human decision.

## Roadmap

1. **Live pull** — replace the static bundle with a SMART-on-FHIR `Patient/{id}/$everything`
   query against the public HAPI test server, then run the existing extractors unchanged.
2. **Real EDC field mapping** — map SDV rows onto an actual Rave/Veeva field shape so the
   output lines up with what a data manager reconciles.
3. **Terminology validation** — check codes against a value set via a terminology service.

## License

MIT — see [LICENSE](LICENSE).
