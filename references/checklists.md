# Team of Agents (TOA) — Plain-English Verifier Checklists

Use the matching checklist during **Gate 4 (Verifier)** so quality checks stay
fast, fair, and grounded in exact source text.

---

## 1. Business Memos, Emails & Reports
- [ ] Answers every part of the user's request directly (no fluff intro).
- [ ] Stays within the requested word count / format.
- [ ] Uses **final** numbers/dates only (draft estimates and distractors excluded).
- [ ] Names owners/deadlines exactly as written in the source (never guessed).
- [ ] Zero leaked API keys, passwords, private URLs, or personal data.

## 2. Research & Fact-Check Briefs
- [ ] Every number, date, quote, and name traces to a provided source.
- [ ] Claims without evidence are removed or clearly flagged as unverified.
- [ ] Contradictions between two sources are explicitly called out.
- [ ] Exact verbatim wording preserved where precision matters (no risky paraphrasing).

## 3. Spreadsheets, Totals & Math Checks
- [ ] Every column, unit, and currency matches the source.
- [ ] All sums, percentages, and differences are recomputed independently.
- [ ] Duplicate rows, archived periods, and distractors are excluded.
- [ ] Any arithmetic mismatch in the source notes is flagged clearly.

## 4. Code & Pull Request Reviews
- [ ] Flags real bugs, edge cases, and security/secret leaks first.
- [ ] Cites exact file names and line numbers for every finding.
- [ ] Suggests **minimal** targeted fixes (no unrequested full rewrites).
- [ ] Confirms existing behavior and comments are preserved unless change is required.
- [ ] Ends with `PASS`, `REVISE` (patch directives), or `ESCALATE`.
