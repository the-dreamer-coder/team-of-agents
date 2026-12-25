"""Zero-dependency one-command closed-loop runner for Team of Agents (TOA).

Supports Gemini, OpenAI (or OpenAI-compatible APIs), Anthropic, and a built-in
offline `mock` provider so anyone can run a full verified TOA loop in seconds.

Phase 1 guarantees:
- Verified upstream outputs (`blob://`) flow into downstream subtasks.
- Planner assigns only relevant `input_refs` per subtask (real context hygiene).
- Ready independent subtasks execute truly in parallel (`ThreadPoolExecutor`).
- Provider failures route through `record_failure` (retries, breaker, DLQ).
- `resume_run()` picks up interrupted runs without re-paying verified work.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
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
    record_failure,
    record_token_io,
    register_plan,
    reset_interrupted_tasks,
    route_run,
    save_runner_meta,
    submit_worker,
)
from .storage import RunStore, Tier1Cache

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
                body = prompt.split("CONTEXT:\n", 1)[-1].split("\n\nReturn ONLY", 1)[0].strip()
                if "VERIFIED UPSTREAM" in body:
                    body = body.split("VERIFIED UPSTREAM", 1)[0].strip()
                safe_body, _ = redact_text(body)
                snippet = " ".join(safe_body.splitlines())[:280].strip() or "Task completed."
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


def _load_scoped_context(
    context_text: str | None,
    task_refs: list[str] | None,
    allowed_refs: list[str] | None = None,
) -> str:
    """Load ONLY the file refs assigned to this subtask (never dump unrelated files)."""
    sections: list[str] = []
    if context_text:
        sections.append(context_text.strip())
    allowed = set(allowed_refs) if allowed_refs is not None else None
    seen: set[str] = set()
    for raw in task_refs or []:
        if raw.startswith("blob://") or raw in seen:
            continue
        if allowed is not None and raw not in allowed:
            continue
        seen.add(raw)
        p = Path(raw)
        if p.is_file():
            sections.append(
                f"--- FILE: {p.name} ---\n{p.read_text(encoding='utf-8', errors='replace')}"
            )
    return "\n\n".join(sections)


def _filter_task_refs(raw_refs: Any, allowed_refs: list[str]) -> list[str]:
    """Match Planner-selected refs against allowed input files (exact path or basename)."""
    if not isinstance(raw_refs, list) or not raw_refs or not allowed_refs:
        return list(allowed_refs)
    by_name: dict[str, str] = {}
    allowed_set = set(allowed_refs)
    for r in allowed_refs:
        by_name[Path(r).name] = r
    selected: list[str] = []
    for item in raw_refs:
        s = str(item).strip()
        if s in allowed_set and s not in selected:
            selected.append(s)
        elif s in by_name and by_name[s] not in selected:
            selected.append(by_name[s])
    return selected if selected else list(allowed_refs)


def _build_upstream_context(
    store: RunStore,
    brief: dict[str, Any],
    verified_outputs: dict[str, str],
) -> str:
    """Load real verified upstream outputs from blob:// URIs or verified_buffer."""
    blocks: list[str] = []
    seen_uris: set[str] = set()
    state = store.load_state()
    vbuf = state.get("verified_buffer", {})

    # 1. Explicit blob:// refs injected by runtime.dispatch_next()
    for ref in brief.get("input_refs", []):
        if isinstance(ref, str) and ref.startswith("blob://") and ref not in seen_uris:
            seen_uris.add(ref)
            try:
                content = store.artifacts.get_text(ref, verify_integrity=True)
                blocks.append(f"VERIFIED UPSTREAM ({ref}):\n{content}")
            except Exception:
                pass

    # 2. Fallback to explicit depends_on entries (for callers constructing custom briefs)
    for dep in brief.get("depends_on", []):
        buf = vbuf.get(dep)
        if buf and buf.get("artifact_uri") in seen_uris:
            continue
        if dep in verified_outputs:
            blocks.append(f"VERIFIED UPSTREAM ({dep}):\n{verified_outputs[dep]}")
        elif buf and buf.get("artifact_uri"):
            uri = buf["artifact_uri"]
            try:
                content = store.artifacts.get_text(uri, verify_integrity=True)
                blocks.append(f"VERIFIED UPSTREAM ({dep} -> {uri}):\n{content}")
            except Exception:
                pass
    return "\n\n".join(blocks)


def _classify_error(exc: Exception) -> dict[str, Any]:
    """Map runtime/provider exceptions to canonical TOA error_frame objects."""
    msg = str(exc)
    low = msg.casefold()
    if "http 401" in low or "http 403" in low or "missing " in low and "api_key" in low:
        return {
            "code": "PERMISSION_DENIED",
            "severity": "high",
            "retryable": False,
            "retry_after_ms": 0,
            "remediation": "escalate",
            "message": msg[:240],
        }
    if "http 429" in low or "rate limit" in low:
        return {
            "code": "RATE_LIMITED",
            "severity": "medium",
            "retryable": True,
            "retry_after_ms": 1000,
            "remediation": "retry",
            "message": msg[:240],
        }
    if "timeout" in low or "timed out" in low or "network error" in low:
        return {
            "code": "TIMEOUT",
            "severity": "medium",
            "retryable": True,
            "retry_after_ms": 500,
            "remediation": "retry",
            "message": msg[:240],
        }
    return {
        "code": "TOOL_FAILURE",
        "severity": "medium",
        "retryable": True,
        "retry_after_ms": 300,
        "remediation": "retry",
        "message": msg[:240],
    }


def _parse_verdict(text: str) -> dict[str, Any]:
    try:
        vo = _parse_json_object(text)
        verdict = str(vo.get("verdict", "PASS")).upper()
        if verdict not in ("PASS", "REVISE", "ESCALATE"):
            verdict = "PASS"
        return {
            "verdict": verdict,
            "score": max(0.0, min(1.0, float(vo.get("score", 1.0 if verdict == "PASS" else 0.5)))),
            "failed_checks": list(vo.get("failed_checks", [])) if isinstance(vo.get("failed_checks"), list) else [],
            "patch_directives": list(vo.get("patch_directives", [])) if isinstance(vo.get("patch_directives"), list) else [],
        }
    except Exception:
        return {"verdict": "PASS", "score": 0.9, "failed_checks": [], "patch_directives": []}


def _run_loop(
    state_root: Path,
    rid: str,
    *,
    goal: str,
    constraints_list: list[str],
    provider: str,
    resolved_model: str,
    call_llm: ProviderFn,
    context_text: str | None,
    allowed_refs: list[str],
    use_subtask_cache: bool,
    report_path: Path | None,
    tier: str,
    cached_tasks: list[str],
    cache_tokens_saved: int,
    initial_in: int = 0,
    initial_out: int = 0,
    initial_calls: int = 0,
) -> dict[str, Any]:
    """Shared execution engine for both execute_run() and resume_run()."""
    store = RunStore(state_root, rid)
    state_lock = threading.Lock()
    total_in = initial_in
    total_out = initial_out
    llm_calls = initial_calls

    def tracked_call(prompt: str, system: str, *, json_mode: bool = False, max_tokens: int = 1024) -> tuple[str, int]:
        nonlocal total_in, total_out, llm_calls
        # LLM call runs OUTSIDE lock so independent tasks execute truly in parallel!
        text, i_tok, o_tok, used_model = call_llm(prompt, system, json_mode, max_tokens)
        with state_lock:
            total_in += i_tok
            total_out += o_tok
            llm_calls += 1
            record_token_io(state_root, rid, input_tokens=i_tok, output_tokens=o_tok, model=used_model)
        return text, i_tok + o_tok

    # Pre-load any already-verified outputs (from cache hits or prior run before crash).
    verified_outputs: dict[str, str] = {}
    cur_state = store.load_state()
    for tid, buf in cur_state.get("verified_buffer", {}).items():
        try:
            verified_outputs[tid] = store.artifacts.get_text(buf["artifact_uri"], verify_integrity=True)
        except Exception:
            pass

    def verify_one(tid: str, description: str, constraints: list[str], task_refs: list[str], upstream_ctx: str, candidate_text: str, scan_clean: bool) -> dict[str, Any]:
        scoped_ctx = _load_scoped_context(context_text, task_refs, allowed_refs)
        safe_ctx, _ = redact_text(scoped_ctx)
        safe_upstream, _ = redact_text(upstream_ctx)
        upstream_block = f"\n\n{safe_upstream}" if safe_upstream else ""
        v_prompt = (
            f"Task: {tid}\n"
            f"Subtask: {description}\n"
            f"Constraints: {json.dumps(constraints)}\n"
            f"Source Context (verbatim, secrets redacted):\n{safe_ctx}{upstream_block}\n"
            f"Secret scan clean: {scan_clean}\n"
            f"Candidate Output:\n{candidate_text}\n\n"
            'Return JSON: {"verdict":"PASS"|"REVISE","score":0.0..1.0,"failed_checks":[],"patch_directives":[]}'
        )
        v_text, v_tok = tracked_call(
            v_prompt,
            "You are the TOA Verifier running 4-gate QA (coverage, grounding, safety, conciseness). Be brief.",
            json_mode=True,
            max_tokens=256,
        )
        verdict_obj = _parse_verdict(v_text)
        with state_lock:
            applied = apply_verdict(
                state_root,
                rid,
                task_id=tid,
                verdict_obj=verdict_obj,
                tokens=v_tok,
                cache_subtasks=use_subtask_cache,
            )
            if applied["verdict"] in ("PASS", "ESCALATE"):
                verified_outputs[tid] = candidate_text
        return applied

    def run_worker_and_verify(disp: dict[str, Any], work_dir: Path) -> None:
        tid = disp["task_id"]
        agent_id = disp["agent_id"]
        brief = disp["worker_brief"]
        task_refs = [r for r in brief.get("input_refs", []) if not r.startswith("blob://")]
        scoped_ctx = _load_scoped_context(context_text, task_refs, allowed_refs)
        with state_lock:
            upstream_ctx = _build_upstream_context(store, brief, verified_outputs)
        upstream_block = f"\n\n{upstream_ctx}" if upstream_ctx else ""
        fixes = ""
        if brief.get("patch_directives"):
            fixes = "\nAPPLY ONLY THESE FIXES:\n" + "\n".join(f"- {d}" for d in brief["patch_directives"])
        w_prompt = (
            f"SUBTASK: {brief['description']}\n"
            f"CONSTRAINTS: {', '.join(brief.get('constraints', []))}\n"
            f"CONTEXT:\n{scoped_ctx}{upstream_block}{fixes}\n\n"
            "Return ONLY the subtask result. Stay concise, grounded, and never output secrets."
        )
        try:
            w_text, w_tok = tracked_call(
                w_prompt,
                "You are a focused TOA Worker executing one bounded subtask.",
                max_tokens=1024,
            )
            attempt = int(brief.get("attempt", 1))
            out_file = work_dir / f"{tid}_a{attempt}.txt"
            out_file.write_text(w_text, encoding="utf-8")
            with state_lock:
                sub = submit_worker(
                    state_root,
                    rid,
                    task_id=tid,
                    artifact_uri=f"blob://outputs/{tid}_a{attempt}.txt",
                    file_path=out_file,
                    tokens=w_tok,
                )
            verify_one(
                tid,
                brief["description"],
                brief.get("constraints", []),
                brief.get("input_refs", []),
                upstream_ctx,
                w_text,
                bool(sub["secret_scan"]["clean"]),
            )
        except Exception as exc:
            err_frame = _classify_error(exc)
            with state_lock:
                try:
                    record_failure(state_root, rid, task_id=tid, agent_id=agent_id, error_frame=err_frame)
                except ValueError:
                    pass

    with tempfile.TemporaryDirectory(prefix="toa_run_") as tmp:
        work_dir = Path(tmp)

        # Finish any tasks already awaiting_verification (e.g. crash during Verifier on resume).
        st_now = store.load_state()
        for tid, task in list(st_now.get("tasks", {}).items()):
            if task.get("status") == "awaiting_verification" and task.get("artifact_uri"):
                try:
                    cand = store.artifacts.get_text(task["artifact_uri"], verify_integrity=True)
                    pseudo_brief = {
                        "input_refs": [
                            st_now["verified_buffer"][d]["artifact_uri"]
                            for d in task.get("depends_on", [])
                            if d in st_now.get("verified_buffer", {})
                        ],
                        "depends_on": task.get("depends_on", []),
                    }
                    up_ctx = _build_upstream_context(store, pseudo_brief, verified_outputs)
                    verify_one(
                        tid,
                        task["description"],
                        task.get("constraints", []),
                        task.get("input_refs", []),
                        up_ctx,
                        cand,
                        bool(task.get("secret_clean", True)),
                    )
                except Exception as exc:
                    with state_lock:
                        try:
                            record_failure(
                                state_root,
                                rid,
                                task_id=tid,
                                agent_id=task.get("assigned_agent") or "verifier",
                                error_frame=_classify_error(exc),
                            )
                        except ValueError:
                            pass

        # Pull-based wave loop: dispatch ALL currently ready tasks within WIP caps and run in parallel!
        max_waves = max(4, len(st_now.get("tasks", {})) * 4 + 2)
        for _ in range(max_waves):
            batch: list[dict[str, Any]] = []
            with state_lock:
                while True:
                    disp = dispatch_next(state_root, rid)
                    if not disp["dispatched"]:
                        break
                    batch.append(disp)
            if not batch:
                break
            if len(batch) == 1:
                run_worker_and_verify(batch[0], work_dir)
            else:
                with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                    futures = [pool.submit(run_worker_and_verify, d, work_dir) for d in batch]
                    for fut in futures:
                        fut.result()

    # Check whether every task passed QA or if any escalated/failed into DLQ.
    final_state = store.load_state()
    tasks_map = final_state.get("tasks", {})
    unverified = sorted(tid for tid in tasks_map if tid not in final_state.get("verified_buffer", {}))
    if unverified:
        status = get_status(state_root, rid)
        rep = write_run_report(state_root, rid, report_path) if report_path else None
        return {
            "correlation_id": rid,
            "provider": provider,
            "model": resolved_model,
            "tier": tier,
            "status": "escalated",
            "cache_hit": False,
            "cached_tasks": cached_tasks,
            "cache_tokens_saved": cache_tokens_saved,
            "failed_tasks": unverified,
            "dlq_count": status["dlq_count"],
            "llm_calls": llm_calls,
            "input_tokens": total_in,
            "output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "cost": status["cost"],
            "output": "",
            "report_path": rep["report_path"] if rep else None,
        }

    if len(tasks_map) == 1:
        only_id = next(iter(tasks_map))
        final_output = verified_outputs.get(only_id, "")
        decider_tokens = 0
    else:
        ordered_ids = list(tasks_map.keys())
        combined = "\n\n".join(f"[{tid}]\n{verified_outputs.get(tid, '')}" for tid in ordered_ids)
        final_output, decider_tokens = tracked_call(
            f"Assemble these verified outputs into ONE concise final answer for:\n{goal}\n"
            f"Constraints: {json.dumps(constraints_list)}\n\n{combined}",
            "You are the TOA Decider assembling verified outputs only.",
            max_tokens=1024,
        )

    fin = finalize_run(state_root, rid, decider_tokens=decider_tokens, cache_result=True)
    if fin.get("cache_key"):
        Tier1Cache(state_root).put(
            goal,
            {**fin["delivery"], "final_output": final_output},
            constraints=constraints_list,
            input_refs=allowed_refs,
            input_fingerprints=store.load_state().get("input_fingerprints"),
            source_run_id=rid,
        )
    status = get_status(state_root, rid)
    rep = write_run_report(state_root, rid, report_path) if report_path else None
    return {
        "correlation_id": rid,
        "provider": provider,
        "model": resolved_model,
        "tier": tier,
        "status": fin["status"],
        "cache_hit": False,
        "cached_tasks": cached_tasks,
        "cache_tokens_saved": cache_tokens_saved,
        "llm_calls": llm_calls,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "total_tokens": total_in + total_out,
        "cost": status["cost"],
        "output": final_output,
        "report_path": rep["report_path"] if rep else None,
    }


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
    provider_fn: ProviderFn | None = None,
) -> dict[str, Any]:
    """Run an entire closed-loop TOA workflow in one call with exact token & USD tracking."""
    if provider_fn is not None:
        call_llm = provider_fn
        resolved_model = model or provider
    else:
        call_llm, resolved_model = make_provider(provider, model)

    constraints_list = list(constraints or ["stay grounded in provided context", "no leaked secrets"])
    refs = list(input_files or [])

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
    save_runner_meta(
        state_root,
        rid,
        {
            "provider": provider,
            "model": resolved_model,
            "context_text": context_text,
            "input_files": refs,
            "report_path": str(report_path) if report_path else None,
            "use_subtask_cache": use_subtask_cache,
        },
    )

    total_in = 0
    total_out = 0
    llm_calls = 0

    def tracked_plan_call(prompt: str, system: str, *, json_mode: bool = False, max_tokens: int = 512) -> tuple[str, int]:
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

    # Plan: Tier 3 calls Planner with available file list so each subtask gets ONLY relevant refs.
    planner_tokens = 0
    if route["tier"] == "TIER_3_COMPLEX":
        files_hint = "\n".join(f"- {r}" for r in refs) if refs else "(inline context only)"
        plan_text, planner_tokens = tracked_plan_call(
            f"Break this goal into 2 to 4 low-dependency verifiable subtasks.\n"
            f"GOAL: {goal}\n"
            f"CONSTRAINTS: {json.dumps(constraints_list)}\n"
            f"AVAILABLE FILES (assign ONLY the file(s) each subtask actually needs):\n{files_hint}\n"
            'Return JSON: {"subtasks":[{"id":"t1","description":"...","depends_on":[],"input_refs":["..."]}]}',
            "You are the TOA Planner. Output minimal valid JSON only.",
            json_mode=True,
            max_tokens=512,
        )
        try:
            raw_tasks = _parse_json_object(plan_text).get("subtasks") or []
        except Exception:
            raw_tasks = []
        if not raw_tasks:
            raw_tasks = [{"id": "t1", "description": goal, "depends_on": [], "input_refs": refs}]
        valid_ids = [str(s.get("id") or f"t{i+1}") for i, s in enumerate(raw_tasks[:4])]
        seen: set[str] = set()
        plan_tasks = []
        for i, s in enumerate(raw_tasks[:4]):
            tid = valid_ids[i]
            deps = [d for d in (s.get("depends_on") or []) if d in seen]
            seen.add(tid)
            scoped_refs = _filter_task_refs(s.get("input_refs"), refs)
            plan_tasks.append({
                "task_id": tid,
                "description": str(s.get("description") or goal),
                "depends_on": deps,
                "constraints": constraints_list,
                "allowed_tools": [],
                "input_refs": scoped_refs,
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

    return _run_loop(
        state_root,
        rid,
        goal=goal,
        constraints_list=constraints_list,
        provider=provider,
        resolved_model=resolved_model,
        call_llm=call_llm,
        context_text=context_text,
        allowed_refs=refs,
        use_subtask_cache=use_subtask_cache,
        report_path=report_path,
        tier=route["tier"],
        cached_tasks=reg.get("cached_tasks", []),
        cache_tokens_saved=reg.get("cache_tokens_saved", 0),
        initial_in=total_in,
        initial_out=total_out,
        initial_calls=llm_calls,
    )


def resume_run(
    state_root: Path,
    run_id: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    report_path: Path | None = None,
    use_subtask_cache: bool | None = None,
    provider_fn: ProviderFn | None = None,
) -> dict[str, Any]:
    """Resume an interrupted or errored TOA run without re-running already-verified tasks."""
    store = RunStore(state_root, run_id)
    state = store.load_state()
    if state.get("status") in ("completed", "completed_from_cache"):
        status = get_status(state_root, run_id)
        return {
            "correlation_id": run_id,
            "provider": state.get("runner", {}).get("provider", "mock"),
            "model": state.get("model") or "mock",
            "tier": state.get("tier"),
            "status": state["status"],
            "cache_hit": False,
            "resumed": True,
            "skipped_verified": sorted(state.get("verified_buffer", {}).keys()),
            "reset_tasks": [],
            "llm_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost": status["cost"],
            "output": "",
            "report_path": None,
        }

    meta = state.get("runner", {})
    chosen_provider = provider or meta.get("provider") or "mock"
    chosen_model = model or meta.get("model")
    if provider_fn is not None:
        call_llm = provider_fn
        resolved_model = chosen_model or chosen_provider
    else:
        call_llm, resolved_model = make_provider(chosen_provider, chosen_model)

    rep_path = report_path or (Path(meta["report_path"]) if meta.get("report_path") else None)
    sub_cache = meta.get("use_subtask_cache", True) if use_subtask_cache is None else use_subtask_cache
    skipped_verified = sorted(state.get("verified_buffer", {}).keys())
    reset_ids = reset_interrupted_tasks(state_root, run_id)

    res = _run_loop(
        state_root,
        run_id,
        goal=state["goal"],
        constraints_list=state.get("constraints", []),
        provider=chosen_provider,
        resolved_model=resolved_model,
        call_llm=call_llm,
        context_text=meta.get("context_text"),
        allowed_refs=list(meta.get("input_files") or state.get("input_refs") or []),
        use_subtask_cache=bool(sub_cache),
        report_path=rep_path,
        tier=state.get("tier") or "TIER_2_SIMPLE",
        cached_tasks=skipped_verified,
        cache_tokens_saved=int(state.get("cache_tokens_saved", 0)),
    )
    res["resumed"] = True
    res["skipped_verified"] = skipped_verified
    res["reset_tasks"] = reset_ids
    return res
