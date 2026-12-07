# AI Code Quality Audit Report
**Target**: `C:\Users\Seasky\BO_analisis-main\BO_analisis-main`
**Status**: CLEAN
**Tool**: ai-slop-detector 3.20.0

## Executive Summary
| Metric | Score | Status | Description |
| :--- | :--- | :--- | :--- |
| **Weighted Deficit Score** | 1.58 | CLEAN | Closer to 0.0 is better. High score indicates low logic density. |
| **Inflation (Jargon)** | 0.00 | - | Density of non-functional 'marketing' terms. |

## Finding Summary
| Total | Affected Files | Critical | High | Medium | Low |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 0 | 0 | 1 | 0 |

_Finding totals are evidence independent of the weighted deficit status._

## Findings (1)

| Severity | Location | Rule / ID | Finding | Fix |
|---|---|---|---|---|
| MEDIUM | `app.py:1969` | `god_function` `Fa23d3b756bca` | God function 'refrescar_tabla_attach': 54 logic lines (limit 50) | Break into smaller single-responsibility functions. Each function should do one thing and fit on one screen. |

### Files

| File | Score | Status | Findings |
|---|---:|---|---:|
| `app.py` | 2.0 | CLEAN | 1 |
| `core/bo_processor.py` | 0.0 | CLEAN | 0 |
| `core/catalogo.py` | 0.0 | CLEAN | 0 |
| `core/db_manager.py` | 0.0 | CLEAN | 0 |
| `init_db.py` | 0.0 | CLEAN | 0 |

## Hollow Review Candidates (not scored)

- Hollow channel: 0 review candidate(s), not scored  -  71 functions, 35 not decidable
- Files by state: MEASURED 5
- Why functions were not decidable: open_call 35, context_manager 20
- Docstring promises: 0 docstring promise(s): 0 contradicted (0 candidate(s), 0 merged into a finding), 0 undecided, 0 with the structure, 0 delegated, 0 not evaluated
- A candidate is evidence for a review, not a verdict; it does not change the score.

## Scan Coverage
| Analyzed | Python | JS/TS | Go | Rust | Excluded Supported Source Files | Unsupported Source Files |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 5 | 5 | 0 | 0 | 0 | 5137 | 0 |

Excluded test files: 0; excluded by custom ignore rules: 0


_JSON output includes each excluded path and its matching ignore rule._

## Next Steps
1. The score is below every threshold; 1 lower-severity pattern finding(s) are open for review.

---

_Additional diagnostics: the findings above are the result._

## Project Metrics
| Metric | Value | Healthy Direction | What It Means |
| :--- | ---: | :---: | :--- |
| Average Deficit Score | ✅ 0.4/100 | Lower | Mean file risk; 0 is clean, 100 is severe. |
| Weighted Deficit Score | ✅ 1.6/100 | Lower | Same risk score, weighted by each file's lines of code. |
| Logic Density Ratio (LDR) | ✅ 100.00% | Higher | Share of code lines that contain real implementation. |
| Inflation-to-Code Ratio (ICR) | ✅ 0.00x | Lower | Unjustified jargon compared with average cyclomatic complexity. |
| Dependency Usage Ratio (DDC) | ✅ 100.00% | Higher | Imported libraries that are referenced by runtime code. |

_Deficit bands: CLEAN <30  |  SUSPICIOUS 30-50  |  INFLATED 50-70  |  CRITICAL >=70_

## ML Scoring Capability
- **Status:** `disabled`
- **Reason:** No ML model artifact was configured for this run.
- ML scoring is an optional secondary signal; core scoring remains deterministic.

## Structural Coherence
| Metric | Value |
| :--- | :--- |
| Structure coherence | 71% (Higher is more cohesive) |
| Checked | full |
| What it means | How structurally connected the project's files are to each other; higher means more cohesive. |
