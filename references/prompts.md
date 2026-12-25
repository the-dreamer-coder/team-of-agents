# Team of Agents (TOA) — Copy-Paste Starter Prompts

Zero setup required. Paste any prompt below into your AI chat after loading TOA.

---

## 1. Grounded Fact-Check Brief *(Research & Reports)*
> Use **Team of Agents (TOA)** in chat-only mode.
> Goal: Turn the notes below into a short executive brief (under 150 words).
> Constraints: Use ONLY facts explicitly in the notes; quote exact numbers/dates; exclude drafts and distractors; run the 4-gate Verifier check before replying.
>
> Notes: [paste your text here]

## 2. Secret-Leak & Safety Check *(Before Sharing Anything)*
> Use **Team of Agents (TOA)** in chat-only mode.
> Goal: Review this draft before I publish or share it externally.
> Constraints: Flag any exposed API keys, passwords, tokens, private URLs, or personal data (never echo the raw secret — redact it); check tone and clarity; list only exact fixes needed.
>
> Draft: [paste your draft here]

## 3. Multi-Step Plan & Verify *(Projects & Ops)*
> Use **Team of Agents (TOA)** in chat-only mode.
> Goal: [describe your project]
> Constraints: Break into the smallest clean list of steps; list dependencies clearly; verify every step against my constraints; if one step has a gap, revise ONLY that step.

## 4. Careful Code / PR Review *(Developers)*
> Use **Team of Agents (TOA)** in chat-only mode.
> Goal: Review this code change for bugs, edge cases, and security/secret leaks.
> Constraints: Minimal comments only — no full rewrites; cite exact lines for every issue; end with `PASS`, `REVISE` (targeted fixes), or `ESCALATE`.
>
> Diff / code: [paste diff here]

## 5. Surgical Revision *(Fix Only What Failed)*
> Use **Team of Agents (TOA)** — **surgical rework only**.
> Keep every approved section unchanged. Apply ONLY these targeted fixes and re-run the 4-gate Verifier check on the changed section:
> - [fix 1]
> - [fix 2]
>
> Current draft: [paste draft here]
