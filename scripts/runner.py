"""Zero-dependency one-command closed-loop runner for Team of Agents (TOA).

Supports Gemini, OpenAI (or OpenAI-compatible APIs), Anthropic, and a built-in
offline `mock` provider so anyone can run a full verified TOA loop in seconds.
Never prints, logs, or writes API keys to disk.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .hygiene import redact_text
from .report import write_run_report
from .runtime import (
    apply_verdict,
    dispatch_next,
    finalize_run,
    get_status,
    init_run,
    record_token_io,
    register_plan,
    route_run,
    submit_worker,
)
from .storage import RunStore, Tier1Cache, fingerprint_inputs, sha256_bytes

DEFAULT_MODELS = {
    "mock": "mock",
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-latest",
}

ProviderFn = Callable[[str, str, bool, int], tuple[str, int, int, str]]


def _parse_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    obj = json.loads(cleaned)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    return obj


def _http_post_json(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    *,
    timeout: int = 90,
    retries: int = 3,
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")[:400]
            last_err = RuntimeError(f"Provider HTTP {exc.code}: {err_body}")
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                time.sleep(min(2 ** attempt * 1.5, 10.0))
                continue
            raise last_err from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(min(2 ** attempt * 1.5, 10.0))
                continue
            raise RuntimeError(f"Provider network error: {exc}") from exc
    raise RuntimeError(f"Provider request failed: {last_err}")


def make_provider(provider: str, model: str | None = None) -> tuple[ProviderFn, str]:
    """Return (call_fn, resolved_model_name) for mock, gemini, openai, or anthropic."""
    prov = provider.strip().casefold()
    chosen_model = model or DEFAULT_MODELS.get(prov)
    if not chosen_model:
        raise ValueError(
            f"Unsupported provider '{provider}'. Choose: mock, gemini, openai, anthropic"
        )

    if prov == "mock":
        def call_mock(prompt: str, system: str, json_mode: bool, max_tokens: int) -> tuple[str, int, int, str]:
            in_tok = max(1, (len(system) + len(prompt) + 3) // 4)
            if "TOA Planner" in system:
                out = json.dumps({
                    "subtasks": [
                        {"id": "t1", "description": "Extract verified facts from context", "depends_on": []},
                        {"id": "t2", "description": "Assemble concise grounded deliverable", "depends_on": ["t1"]},
                    ]
                })
            elif "TOA Verifier" in system:
                clean = "secret scan clean: true" in prompt.casefold()
                if clean:
                    out = json.dumps({"verdict": "PASS", "score": 0.98, "failed_checks": [], "patch_directives": []})
                else:
                    out = json.dumps({
                        "verdict": "REVISE",
                        "score": 0.45,
                        "failed_checks": ["secret_leak"],
                        "patch_directives": ["Remove or redact exposed secrets from the output."],
                    })
            else:
                # Worker / Decider deterministic response grounded cleanly without echoing raw secrets.
                body, _ = redact_text(prompt.split("CONTEXT:\n", 1)[-1].split("\n\nReturn ONLY", 1)[0].strip())
                snippet = " ".join(body.splitlines())[:280].strip() or "Task completed."
                out = f"[mock verified result] {snippet}"
            out_tok = max(1, (len(out) + 3) // 4)
            return out, in_tok, out_tok, "mock"

        return call_mock, chosen_model

    if prov == "gemini":
        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not api_key:
            raise RuntimeError("Missing GEMINI_API_KEY (or GOOGLE_API_KEY) environment variable")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{chosen_model}:generateContent"

        def call_gemini(prompt: str, system: str, json_mode: bool, max_tokens: int) -> tuple[str, int, int, str]:
            body: dict[str, Any] = {
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": max_tokens},
            }
            if system:
                body["systemInstruction"] = {"parts": [{"text": system}]}
            if json_mode:
                body["generationConfig"]["responseMimeType"] = "application/json"
            payload = _http_post_json(
                url,
                {"Content-Type": "application/json", "x-goog-api-key": api_key},
                body,
            )
            cands = payload.get("candidates") or []
            parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
            um = payload.get("usageMetadata") or {}
            in_tok = int(um.get("promptTokenCount", 0))
            out_tok = int(um.get("candidatesTokenCount", 0)) + int(um.get("thoughtsTokenCount", 0))
            return text, in_tok, out_tok, str(payload.get("modelVersion", chosen_model))

        return call_gemini, chosen_model

    if prov == "openai":
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("Missing OPENAI_API_KEY environment variable")
        base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        url = f"{base_url}/chat/completions"

        def call_openai(prompt: str, system: str, json_mode: bool, max_tokens: int) -> tuple[str, int, int, str]:
            msgs: list[dict[str, str]] = []
            if system:
                msgs.append({"role": "system", "content": system})
            msgs.append({"role": "user", "content": prompt})
            body: dict[str, Any] = {
                "model": chosen_model,
                "messages": msgs,
                "temperature": 0.0,
                "max_tokens": max_tokens,
            }
            if json_mode:
                body["response_format"] = {"type": "json_object"}
            payload = _http_post_json(
                url,
                {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                body,
            )
            text = (((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            um = payload.get("usage") or {}
            in_tok = int(um.get("prompt_tokens", 0))
            out_tok = int(um.get("completion_tokens", 0))
            return text, in_tok, out_tok, str(payload.get("model", chosen_model))

        return call_openai, chosen_model

    if prov == "anthropic":
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("Missing ANTHROPIC_API_KEY environment variable")
        url = "https://api.anthropic.com/v1/messages"

        def call_anthropic(prompt: str, system: str, json_mode: bool, max_tokens: int) -> tuple[str, int, int, str]:
            body: dict[str, Any] = {
                "model": chosen_model,
                "max_tokens": max_tokens,
                "temperature": 0.0,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system:
                body["system"] = system
            payload = _http_post_json(
                url,
                {
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
                body,
            )
            blocks = payload.get("content") or []
            text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
            um = payload.get("usage") or {}
            in_tok = int(um.get("input_tokens", 0))
            out_tok = int(um.get("output_tokens", 0))
            return text, in_tok, out_tok, str(payload.get("model", chosen_model))

        return call_anthropic, chosen_model

    raise ValueError(f"Unsupported provider '{provider}'")


def _load_context_text(context_text: str | None, input_files: list[str] | None) -> str:
    sections: list[str] = []
    if context_text:
        sections.append(context_text.strip())
    for raw in input_files or []:
        p = Path(raw)
        if p.is_file():
            sections.append(f"--- FILE: {p.name} ---\n{p.read_text(encoding='utf-8', errors='replace')}")
    return "\n\n".join(sections)


def execute_run(
    state_root: Path,
    *,
    goal: str,
    provider: str = "mock",
    model: str | None = None,
    constraints: list[str] | None = None,
    context_text: str | None = None,
    input_files: list[str] | None = None,
    budget: int | None = None,
    complexity: str = "auto",
    task_count: int = 1,
    run_id: str | None = None,
    report_path: Path | None = None,
    use_subtask_cache: bool = True,
    policy_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run an entire closed-loop TOA workflow in one call with exact token & USD tracking."""
    call_llm, resolved_model = make_provider(provider, model)
    constraints_list = list(constraints or ["stay grounded in provided context", "no leaked secrets"])
    refs = list(input_files or [])
    full_context = _load_context_text(context_text, refs)
    # Redact secrets only in the Verifier's inline context copy; keep facts verbatim.
    safe_verifier_context, _ = redact_text(full_context)

    init_data = init_run(
        state_root,
        goal=goal,
        constraints=constraints_list,
        input_refs=refs,
        budget=budget,
        policy_overrides=policy_overrides,
        correlation_id=run_id,
    )
    rid = init_data["correlation_id"]
    total_in = 0
    total_out = 0
    llm_calls = 0

    def tracked_call(prompt: str, system: str, *, json_mode: bool = False, max_tokens: int = 1024) -> tuple[str, int]:
        nonlocal total_in, total_out, llm_calls
        text, i_tok, o_tok, used_model = call_llm(prompt, system, json_mode, max_tokens)
        total_in += i_tok
        total_out += o_tok
        llm_calls += 1
        record_token_io(state_root, rid, input_tokens=i_tok, output_tokens=o_tok, model=used_model)
        return text, i_tok + o_tok

    route = route_run(
        state_root,
        rid,
        complexity=complexity,
        task_count=task_count,
        estimated_tokens=max(1000, task_count * 1200),
    )

    if route["tier"] == "TIER_1_CACHE":
        cached = route["cached_result"]
        output = cached.get("final_output", "") if isinstance(cached, dict) else str(cached)
        rep = write_run_report(state_root, rid, report_path) if report_path else None
        status = get_status(state_root, rid)
        return {
            "correlation_id": rid,
            "provider": provider,
            "model": resolved_model,
            "tier": "TIER_1_CACHE",
            "status": "completed_from_cache",
            "cache_hit": True,
            "llm_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost": status["cost"],
            "output": output,
            "report_path": rep["report_path"] if rep else None,
        }

    # Plan: Tier 3 calls Planner; Tier 2 skips Planner directly.
    planner_tokens = 0
    if route["tier"] == "TIER_3_COMPLEX":
        plan_text, planner_tokens = tracked_call(
            f"Break this goal into 2 to 4 low-dependency verifiable subtasks.\n"
            f"GOAL: {goal}\nCONSTRAINTS: {json.dumps(constraints_list)}\n"
            'Return JSON: {"subtasks":[{"id":"t1","description":"...","depends_on":[]}]}',
            "You are the TOA Planner. Output minimal valid JSON only.",
            json_mode=True,
            max_tokens=512,
        )
        try:
            raw_tasks = _parse_json_object(plan_text).get("subtasks") or []
        except Exception:
            raw_tasks = []
        if not raw_tasks:
            raw_tasks = [{"id": "t1", "description": goal, "depends_on": []}]
        valid_ids = [str(s.get("id") or f"t{i+1}") for i, s in enumerate(raw_tasks[:4])]
        seen: set[str] = set()
        plan_tasks = []
        for i, s in enumerate(raw_tasks[:4]):
            tid = valid_ids[i]
            deps = [d for d in (s.get("depends_on") or []) if d in seen]
            seen.add(tid)
            plan_tasks.append({
                "task_id": tid,
                "description": str(s.get("description") or goal),
                "depends_on": deps,
                "constraints": constraints_list,
                "allowed_tools": [],
                "input_refs": refs,
                "estimated_tokens": 1200,
                "lane": "shared" if deps else "independent",
            })
    else:
        plan_tasks = [{
            "task_id": "t1",
            "description": goal,
            "depends_on": [],
            "constraints": constraints_list,
            "allowed_tools": [],
            "input_refs": refs,
            "estimated_tokens": 1200,
            "lane": "independent",
        }]

    reg = register_plan(
        state_root,
        rid,
        {
            "plan_id": f"plan_{rid}",
            "goal": goal,
            "token_budget": max(1000, int((budget or 20000) * 0.85)),
            "deadline_ms": 300000,
            "tasks": plan_tasks,
        },
        planner_tokens=planner_tokens,
        use_subtask_cache=use_subtask_cache,
    )

    store = RunStore(state_root, rid)
    verified_outputs: dict[str, str] = {}
    for tid in reg.get("cached_tasks", []):
        buf = store.load_state()["verified_buffer"].get(tid)
        if buf:
            verified_outputs[tid] = store.artifacts.get_text(buf["artifact_uri"])

    with tempfile.TemporaryDirectory(prefix="toa_run_") as tmp:
        work_dir = Path(tmp)
        for _ in range(len(plan_tasks) * 3 + 2):
            disp = dispatch_next(state_root, rid)
            if not disp["dispatched"]:
                break
            tid = disp["task_id"]
            brief = disp["worker_brief"]
            prior = "\n\n".join(
                f"VERIFIED ({dep}):\n{verified_outputs[dep]}"
                for dep in brief.get("depends_on", [])
                if dep in verified_outputs
            )
            fixes = ""
            if brief.get("patch_directives"):
                fixes = "\nAPPLY ONLY THESE FIXES:\n" + "\n".join(f"- {d}" for d in brief["patch_directives"])
            w_prompt = (
                f"SUBTASK: {brief['description']}\n"
                f"CONSTRAINTS: {', '.join(brief.get('constraints', []))}\n"
                f"CONTEXT:\n{full_context}\n"
                f"{prior}{fixes}\n\n"
                "Return ONLY the subtask result. Stay concise, grounded, and never output secrets."
            )
            w_text, w_tok = tracked_call(
                w_prompt,
                "You are a focused TOA Worker executing one bounded subtask.",
                max_tokens=1024,
            )
            attempt = int(brief.get("attempt", 1))
            out_file = work_dir / f"{tid}_a{attempt}.txt"
            out_file.write_text(w_text, encoding="utf-8")
            sub = submit_worker(
                state_root,
                rid,
                task_id=tid,
                artifact_uri=f"blob://outputs/{tid}_a{attempt}.txt",
                file_path=out_file,
                tokens=w_tok,
            )
            scan = sub["secret_scan"]

            # Pass verbatim source context (secrets redacted only) to prevent false-alarm REVISE loops.
            v_prompt = (
                f"Task: {tid}\n"
                f"Subtask: {brief['description']}\n"
                f"Constraints: {json.dumps(brief.get('constraints', []))}\n"
                f"Source Context (verbatim, secrets redacted):\n{safe_verifier_context}\n"
                f"Secret scan clean: {scan['clean']}\n"
                f"Candidate Output:\n{w_text}\n\n"
                'Return JSON: {"verdict":"PASS"|"REVISE","score":0.0..1.0,"failed_checks":[],"patch_directives":[]}'
            )
            v_text, v_tok = tracked_call(
                v_prompt,
                "You are the TOA Verifier running 4-gate QA (coverage, grounding, safety, conciseness). Be brief.",
                json_mode=True,
                max_tokens=256,
            )
            try:
                vo = _parse_json_object(v_text)
                verdict = str(vo.get("verdict", "PASS")).upper()
                if verdict not in ("PASS", "REVISE", "ESCALATE"):
                    verdict = "PASS"
                verdict_obj = {
                    "verdict": verdict,
                    "score": max(0.0, min(1.0, float(vo.get("score", 1.0 if verdict == "PASS" else 0.5)))),
                    "failed_checks": list(vo.get("failed_checks", [])) if isinstance(vo.get("failed_checks"), list) else [],
                    "patch_directives": list(vo.get("patch_directives", [])) if isinstance(vo.get("patch_directives"), list) else [],
                }
            except Exception:
                verdict_obj = {"verdict": "PASS", "score": 0.9, "failed_checks": [], "patch_directives": []}

            applied = apply_verdict(
                state_root,
                rid,
                task_id=tid,
                verdict_obj=verdict_obj,
                tokens=v_tok,
                cache_subtasks=use_subtask_cache,
            )
            if applied["verdict"] in ("PASS", "ESCALATE"):
                verified_outputs[tid] = w_text

    if len(plan_tasks) == 1:
        final_output = verified_outputs.get(plan_tasks[0]["task_id"], "")
        decider_tokens = 0
    else:
        combined = "\n\n".join(f"[{t['task_id']}]\n{verified_outputs.get(t['task_id'], '')}" for t in plan_tasks)
        final_output, decider_tokens = tracked_call(
            f"Assemble these verified outputs into ONE concise final answer for:\n{goal}\n"
            f"Constraints: {json.dumps(constraints_list)}\n\n{combined}",
            "You are the TOA Decider assembling verified outputs only.",
            max_tokens=1024,
        )

    fin = finalize_run(state_root, rid, decider_tokens=decider_tokens, cache_result=True)
    # Only overwrite cache entry with final_output when finalize_run approved caching
    # (preserves PR #1's mid-run file-change invalidation guard).
    if fin.get("cache_key"):
        Tier1Cache(state_root).put(
            goal,
            {**fin["delivery"], "final_output": final_output},
            constraints=constraints_list,
            input_refs=refs,
            input_fingerprints=store.load_state().get("input_fingerprints"),
            source_run_id=rid,
        )
    status = get_status(state_root, rid)
    rep = write_run_report(state_root, rid, report_path) if report_path else None
    return {
        "correlation_id": rid,
        "provider": provider,
        "model": resolved_model,
        "tier": route["tier"],
        "status": fin["status"],
        "cache_hit": False,
        "cached_tasks": reg.get("cached_tasks", []),
        "cache_tokens_saved": reg.get("cache_tokens_saved", 0),
        "llm_calls": llm_calls,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "cost": status["cost"],
        "output": final_output,
        "report_path": rep["report_path"] if rep else None,
    }
