# AI-SLOP WORK ORDER
format: ai-slop-work-order/2 markdown work order | records ai-slop-report/1 | tool ai-slop-detector 3.20.0 | engine analysis-cache-v57
target: BO_analisis-main | files 5 | score 0.0 CLEAN (pattern channel only)
items: 0 | work order 0 | backlog 0
ruleset: ai-slop-work-order-rules/2 2.3.0 sha256:af839a4c187797c2b51da1ac69c81a30c5afb7872ed55f36d42bbb8161d51761
mode: auditor

## CONTRACT [FORMAT]
precedence: HARD-STOP > INVARIANTS > ALLOWED > WORK-ORDER > BACKLOG
tags: [FACT] measured by the detector at the locator | [DERIVED] the detector's fix direction, advisory | [NORM] rule for the agent | [NULL] measured as nothing
empty values: NOT-MEASURED | NOT-APPLICABLE: <why> | MISSING
self-falsifier: each item is bound_to sha256 of its file; void_if sha256(file) != bound_to -> the item is VOID: HOLD it, do not repair from this document, re-scan
loop per item: VERIFY -> ACK_OR_REJECT -> FIX -> PROVE -> REPORT
VERIFY: bound_to MATCH, channel COMPLETE or MEASURED, then the rule's question (RULES) on the item's code
PROVE: before the fix: slop-detector snapshot <project> -o before.json (MCP: slop_snapshot); after it: slop-detector prove <project> --before before.json (MCP: slop_prove); expect prove re-scans read-only and compares item by item (prove_state); a finding that disappeared is not a fix. It holds a suppression, @slop.ignore or fp: declaration, a deleted or renamed function, an unparsable file or a rule that failed, an item of a file that did not change, a different measurement (configuration, analyzed files, environment), new findings, a changed test file, and with --decisions a REJECTed item that changed, a change without a decision or an unrelated file. REVIEWABLE is a candidate for review, never an approval: PASS also needs the project's tests passing under an approved test profile (P4) and the operator's acceptance, outside the tool. prove_state: HOLD when the item's symbol is gone; PERSISTS when its id is still there, or its semantic_key is under another id as often as before (moved: a locator is an address in one snapshot); FIXED_CANDIDATE only when its semantic_key and its cause_key are both left fewer times and every other item sharing them kept its id, or none is left; HOLD when its cause_key is still there as often as before (reworded) or the match is ambiguous

## AUTHORITY [NORM]
purpose: evaluate the evidence of each item; the work order is read, nothing is changed
authority: read-only: no file of the target is changed and no code or test from the target is run

## HARD-STOP [NORM]
HS-01 the file's SHA-256 differs from source_sha256 -> HOLD the item
HS-02 the item's channel state is not MEASURED or COMPLETE -> HOLD the item
HS-03 the fix needs a FORBID change -> stop, REPORT HOLD
HS-04 the fix changes a public signature, a return type or code outside the item's span -> stop, needs a decision (D-*)
HS-05 running code from the analyzed repository without an approved test profile
HS-06 a REPORT field filled with placeholder text instead of NOT-MEASURED

## FORBID [NORM]
- a suppression comment or a noqa / pragma marker
- a threshold, weight or config change
- deleting or renaming the function to make the item vanish

## INVARIANTS [NORM]
- score != review candidates: the score comes from the pattern channel only; a candidate never moves it
- FINDING != proven defect; REVIEW_CANDIDATE != defect: both are decided in VERIFY
- UNDECIDED != pass; NOT-MEASURED != 0
- REJECT with evidence is a result, not a failure: it is the false-alarm channel

## ALLOWED [NORM]
A-01 read this document, and the target's files at the bound content when available
A-02 judge each item TP, FP or UNSURE with the evidence shown, and say what more you needed

## LIMITS [FACT]
- an excerpt may not show the whole span; a 'not shown' line names the range to read
- the code shown is the content the scan analyzed; a VOID or MISSING item shows none
- JS/TS and Go locators are lines: a line shift moves them
- a REVIEW_CANDIDATE is not a defect until verified; the score comes from the pattern channel only

## MEASUREMENT [FACT]
| channel | state | denominator |
|---|---|---|
| pattern | COMPLETE | 5 files; 0 findings (critical 0 high 0 medium 0 low 0) |
| hollow | MEASURED | 55 functions; 26 not decidable (open_call 26, context_manager 15) |
| claims | MEASURED | 0 docstring promises; supported 0, delegated 0, undecided 0, contradicted 0 (candidates 0, merged 0), not evaluated 0, unmeasured 0 |

[NULL] review candidates: 0 in the measured channels
[NULL] claims contradicted: 0; an undecided promise is not a pass

## RULES [NORM]
VERIFY question per rule (an item block names its rule):

## FILES [FACT]
bound_to per file: the SHA-256 of the bytes the scan analyzed; binding MATCH, VOID HOLD (the file changed after the scan) or MISSING HOLD (no scan-time hash); an item names its file's row

## WORK-ORDER
order: critical, high, review candidates, medium, low; within each, the items of one family together (same kind, rule, severity, fix, channel and evidence shape)
grouping: display only: every item keeps its own block, its own verdict and its own response line

## BACKLOG
same contract; open the file and work the item as a WORK-ORDER block; its semantic_key and cause_key are in the JSON Lines (--format ai)
NOT-APPLICABLE: every item is in the work order

## RESPONSE-FORM [FORMAT]
one line per item worked, in order, then one summary line:
`<id> ACK|REJECT|HOLD verify=PASS|FAIL fix=<one line|NOT-APPLICABLE: why> prove=PASS|FAIL|NOT-MEASURED evidence=<file:line or test name>`
`SUMMARY worked=<n> ack=<n> reject=<n> hold=<n> proved=<n> not_worked=<n>`
