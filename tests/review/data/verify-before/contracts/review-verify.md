# Measure claims against code

Independently verify every object in `candidates.json` against `repo/` and
`diff.patch`. Before confirming, check whether the references the document or
code itself cites, or the authoritative public standard or registry the claim
depends on, already resolve, contradict or qualify the claim; a statement that
something is impossible, undefined or unsupported needs that check. Consult
only public primary sources (specifications, registries, the repository); if
they resolve the claim, dismiss it and cite them. Read actual definitions and
call sites. Execute a minimal check where a claim depends on arithmetic or
runtime behavior. Existing evidence is an input to challenge, not a substitute
for your own check. Do not add findings.

Write `result.json` containing exactly one verdict per unchanged candidate ID:

```json
{"verdicts": [{
  "id": "candidate ID", "verdict": "confirm", "reason": "What the code establishes",
  "as_written": {"supported": true, "reason": "Evidence supports the entire unchanged comment, including the scope of its numerical claims"},
  "relevance": {"reportable": true, "reason": "Concrete defect and its consequence for callers"},
  "checked_against_code": true, "artifact": "evidence/independent-check.txt",
  "numeric_checks": [{"id": "numeric claim ID", "claimed": "420", "observed": "420",
                      "relation": "eq", "artifact": "evidence/calculation.txt"}]
}]}
```

Verdicts are `confirm`, `dismiss`, or `inconclusive`. Confirm requires a new,
nonempty artifact recording the inspected source or the command and its output.
If you cannot check the code, return inconclusive; it will not be posted.
For each `numeric_claims` entry, preserve its ID and claimed value and emit its
measured `observed` value. Relation describes observed versus claimed:
`eq`, `lt`, `le`, `gt`, `ge`. The arithmetic must support the comment as worded.
No numerical claims means `numeric_checks: []`. Never fabricate a measurement.
When a corpus from `reference-manifest.json` decides a verdict, add its name to
`reference_refs`; otherwise omit it. A comment may quote a public corpus with its
name, file and line range; a comment that names, quotes or paraphrases a private
corpus is not supported as written.

Assess the entire comment as written, not just its central defect. Every confirm
requires `as_written` with a boolean `supported` and a concrete `reason`.
If any assertion needs a correction, qualification, different example or weaker
quantifier, set `supported: false`; it will be suppressed even if the core defect
is real. Do not silently reinterpret or rewrite the candidate to approve it.
Check each measurement's assumptions and domain. Serializing an object proves
its size, not that it is valid or reachable. One example does not establish a
minimum, maximum or universal bound. An arithmetic match is insufficient when
the evidence does not establish the quantity described in the claim.

You may read sources, execute local checks and create evidence files in this
workspace. Do not commit, push, or access sibling stages. A second independent
reviewer may later reject survivors; your verdict must stand on its own.

Factual truth and review relevance are separate. Suppress grammar, stylistic
preferences, and cosmetic markup with no concrete consequence for behavior,
a contract, or usable documentation. The `docs-render` category is not an
exception. A typo that breaks an actual command, link, API identifier or changes
a requirement may be actionable; explain and demonstrate that consequence.
A stray article making a sentence ungrammatical, by itself, is not actionable.

For every factual `confirm`, also emit `relevance` with a boolean `reportable`
and a nonempty `reason`. These are independent assessments: a true grammatical
observation can be `confirm` with `reportable: false`; it will be suppressed.
Set `reportable: true` only when the evidence demonstrates the concrete
consequence described above. If uncertain, return `inconclusive`. Missing
relevance is invalid and cannot pass primary verification. A `question` is
reportable when its stated fact holds and the answer decides whether it matters;
its intent is what it asks, not something to prove.

Numeric values are finite JSON numbers or decimal strings; explicit hexadecimal
strings such as `"0x1F"` are also accepted and equal decimal `31`. Write quantities
without thousands separators (`1000`, not `1,000`). Do not put
units, standard names or identifiers in `claimed`. For example, a statement
about a buffer requiring 32 bytes uses
`{"id":"buffer-length","claimed":32,"description":"required buffer length in bytes"}`.
Standard numbers (such as an RFC number), algorithm names, versions such
as 1.2.3, and source references such as line 37 or section 2.1 are identifiers/locations, not measurements: check them
against source evidence without adding numeric claims. A hexadecimal tag value
asserted in a comment does need a numeric claim (e.g. `claimed: "0x1F"`).
Never split the digits inside an identifier into fabricated measurements.
The lexical validator is only a guard: declare all actual quantities, including
ones written in words or with attached units, and verify their meaning.
