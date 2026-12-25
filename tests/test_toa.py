"""Unit and end-to-end tests for Team of Agents (TOA)."""

from __future__ import annotations

import json
import math
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.fault_tolerance import (
    compute_backoff_ms,
    decide_failure_action,
    is_agent_available,
    record_agent_failure,
    record_agent_success,
)
from scripts.hygiene import scan_text
from scripts.or_engine import (
    compute_budget_summary,
    evaluate_admission,
    kingman_wait_time,
    littles_law_wip,
    utilization_factor,
)
from scripts.report import write_run_report
from scripts.runtime import (
    apply_verdict,
    complete_worker,
    dispatch_next,
    finalize_run,
    get_status,
    init_run,
    load_defaults,
    log_heartbeat,
    record_failure,
    register_plan,
    route_run,
    submit_worker,
)
from scripts.schemas import SCHEMA_FILES, load_schema, validate_instance
from scripts.storage import (
    ArtifactIntegrityError,
    RunStore,
    Tier1Cache,
    UnsafeArtifactURIError,
    VersionConflictError,
    canonical_cache_key,
    read_jsonl,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestSchemas(unittest.TestCase):
    def test_all_schema_files_load(self) -> None:
        for name in SCHEMA_FILES:
            schema = load_schema(name)
            self.assertEqual(
                schema["$schema"], "https://json-schema.org/draft/2020-12/schema"
            )

    def test_envelope_validation_pass_and_fail(self) -> None:
        valid = {
            "protocol_version": "1.0",
            "message_id": "msg_001",
            "correlation_id": "run_abc123",
            "causation_id": "msg_000",
            "sender": "coordinator",
            "recipient": "verifier",
            "type": "command",
            "timestamp": "2026-12-23T12:00:00Z",
            "ttl_ms": 30000,
            "idempotency_key": "task_1_attempt_1",
            "expected_version": 1,
            "payload": {"task_id": "task_1"},
        }
        self.assertEqual(validate_instance("envelope", valid), [])

        # Bool must not pass as integer; unknown fields must fail.
        bad = dict(valid, ttl_ms=True, extra="nope")
        errors = validate_instance("envelope", bad)
        self.assertTrue(any("ttl_ms" in e for e in errors))
        self.assertTrue(any("extra" in e for e in errors))

    def test_verifier_and_error_frame_schemas(self) -> None:
        verdict = {
            "verdict": "REVISE",
            "score": 0.72,
            "failed_checks": ["grounding_evidence"],
            "patch_directives": ["Line 4: cite ref_02"],
            "gates": {
                "requirement_coverage": True,
                "grounding_evidence": False,
                "quality_safety": True,
                "token_efficiency": True,
            },
        }
        self.assertEqual(validate_instance("verifier", verdict), [])
        self.assertTrue(
            validate_instance(
                "verifier", dict(verdict, score=1.5, verdict="MAYBE")
            )
        )

        err = {
            "code": "TIMEOUT",
            "severity": "medium",
            "retryable": True,
            "retry_after_ms": 2000,
            "remediation": "retry",
        }
        self.assertEqual(validate_instance("error_frame", err), [])
        self.assertTrue(
            validate_instance("error_frame", dict(err, code="UNKNOWN_CODE"))
        )


class TestOREngine(unittest.TestCase):
    def test_littles_law_and_kingman(self) -> None:
        self.assertAlmostEqual(littles_law_wip(0.5, 4.0), 2.0)
        self.assertAlmostEqual(utilization_factor(0.5), 1.0)
        self.assertAlmostEqual(utilization_factor(0.8), 4.0)
        self.assertTrue(math.isinf(utilization_factor(1.0)))

        # Full Kingman: ((1^2 + 1^2)/2) * (0.5 / 0.5) * 2000 = 2000
        self.assertAlmostEqual(kingman_wait_time(0.5, 1.0, 1.0, 2000.0), 2000.0)
        # Higher variance doubles wait time
        self.assertAlmostEqual(kingman_wait_time(0.5, 2.0, 0.0, 2000.0), 4000.0)
        self.assertTrue(math.isinf(kingman_wait_time(1.0, 1.0, 1.0, 2000.0)))

    def test_budget_qa_reserve_and_overhead_throttle(self) -> None:
        policy = load_defaults()
        budget = compute_budget_summary(
            10000,
            {"decider": 500, "planner": 700, "coordinator": 500, "worker": 6000},
            policy,
        )
        # QA reserve = 15% of 10000 = 1500; decider already spent 500 -> 1000 reserved left
        self.assertEqual(budget["qa_reserve_target"], 1500)
        self.assertEqual(budget["qa_reserve_remaining"], 1000)
        self.assertEqual(budget["remaining_total"], 2300)
        self.assertEqual(budget["remaining_execution_budget"], 1300)
        self.assertTrue(budget["overhead_exceeded"])

        # Worker cannot dip into QA reserve
        blocked = evaluate_admission(
            active_wip=0,
            total_budget=10000,
            spend_by_role={"decider": 500, "planner": 700, "coordinator": 500, "worker": 6000},
            estimated_tokens=1500,
            role="worker",
            policy=policy,
        )
        self.assertFalse(blocked["allowed"])

        # Verifier CAN use QA reserve
        qa_ok = evaluate_admission(
            active_wip=0,
            total_budget=10000,
            spend_by_role={"decider": 500, "planner": 700, "coordinator": 500, "worker": 6000},
            estimated_tokens=1500,
            role="verifier",
            policy=policy,
            check_wip=False,
        )
        self.assertTrue(qa_ok["allowed"])

        # Low-priority subtask deferred when orchestrator overhead > 15%
        deferred = evaluate_admission(
            active_wip=0,
            total_budget=10000,
            spend_by_role={"decider": 500, "planner": 700, "coordinator": 500, "worker": 1000},
            estimated_tokens=500,
            role="worker",
            policy=policy,
            priority="low",
        )
        self.assertFalse(deferred["allowed"])
        self.assertTrue(any("Low-priority" in r for r in deferred["reasons"]))

    def test_wip_and_rho_throttle(self) -> None:
        policy = {"wip_max": 3, "rho_max": 0.65, "qa_reserve_ratio": 0.15, "overhead_max_ratio": 0.15}
        # active_wip=2 => rho=0.6667 >= 0.65 => throttled before hitting 3/3!
        res = evaluate_admission(
            active_wip=2,
            total_budget=10000,
            spend_by_role={},
            estimated_tokens=100,
            role="worker",
            policy=policy,
        )
        self.assertFalse(res["allowed"])
        self.assertTrue(any("rho=" in r for r in res["reasons"]))


class TestStorageAndHygiene(unittest.TestCase):
    def test_blob_path_traversal_blocked_and_integrity_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RunStore(Path(tmp), "run_safe")
            for bad_uri in [
                "file:///etc/passwd",
                "blob://../secret.txt",
                "blob://outputs/../../escape.txt",
                "blob:///abs/path.txt",
                "blob://win\\path.txt",
                "blob://",
            ]:
                with self.assertRaises(UnsafeArtifactURIError):
                    store.artifacts.put_text(bad_uri, "nope")

            uri = "blob://outputs/t1_v1.md"
            store.artifacts.put_text(uri, "verified content")
            self.assertEqual(store.artifacts.get_text(uri), "verified content")

            # Tamper file directly -> integrity check fails
            raw_path = store.artifacts.artifacts_root / "outputs" / "t1_v1.md"
            raw_path.write_text("tampered", encoding="utf-8")
            with self.assertRaises(ArtifactIntegrityError):
                store.artifacts.get_text(uri)

    def test_tier1_cache_canonical_key_and_ttl(self) -> None:
        k1, _ = canonical_cache_key("  Write   Summary ", ["b", "a", "a"], ["r2", "r1"])
        k2, _ = canonical_cache_key("write summary", ["a", "b"], ["r1", "r2"])
        self.assertEqual(k1, k2)

        with tempfile.TemporaryDirectory() as tmp:
            cache = Tier1Cache(Path(tmp))
            cache.put(
                "Write Summary",
                {"answer": "ok"},
                constraints=["a", "b"],
                ttl_ms=1000,
                current_time_ms=10000,
            )
            self.assertIsNotNone(
                cache.get("write summary", ["b", "a"], current_time_ms=10500)
            )
            self.assertIsNone(
                cache.get("write summary", ["b", "a"], current_time_ms=11000)
            )

    def test_optimistic_version_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            init_run(Path(tmp), goal="conflict check", correlation_id="run_ver")
            store = RunStore(Path(tmp), "run_ver")
            state = store.load_state()
            self.assertEqual(state["version"], 1)
            with self.assertRaises(VersionConflictError):
                store.save_state(state, expected_version=0)

    def test_secret_scanner_redacts_findings(self) -> None:
        clean = scan_text("Revenue grew 12% in Q4 according to ref_01.")
        self.assertTrue(clean["clean"])

        fake_sk = "sk-" + "A" * 24
        dirty = scan_text(f"token: {fake_sk}\npassword=supersecretvalue123")
        self.assertFalse(dirty["clean"])
        self.assertGreaterEqual(dirty["finding_count"], 2)
        serialized = json.dumps(dirty)
        self.assertNotIn(fake_sk, serialized)
        self.assertNotIn("supersecretvalue123", serialized)


class TestFaultTolerance(unittest.TestCase):
    def test_backoff_and_circuit_breaker(self) -> None:
        rng = random.Random(42)
        d1 = compute_backoff_ms(1, base_ms=500, cap_ms=10000, rng=rng)
        d2 = compute_backoff_ms(2, base_ms=500, cap_ms=10000, rng=rng)
        self.assertGreaterEqual(d1, 250)
        self.assertLessEqual(d1, 500)
        self.assertGreaterEqual(d2, 500)
        self.assertLessEqual(d2, 1000)

        breakers: dict = {}
        _, tripped = record_agent_failure(breakers, "w1", now_ms=0, threshold=3, cooldown_ms=30000)
        self.assertFalse(tripped)
        _, tripped = record_agent_failure(breakers, "w1", now_ms=100, threshold=3, cooldown_ms=30000)
        self.assertFalse(tripped)
        _, tripped = record_agent_failure(breakers, "w1", now_ms=200, threshold=3, cooldown_ms=30000)
        self.assertTrue(tripped)
        self.assertFalse(is_agent_available(breakers, "w1", now_ms=1000))
        # Half-open after cooldown
        self.assertTrue(is_agent_available(breakers, "w1", now_ms=30200))
        record_agent_success(breakers, "w1")
        self.assertEqual(breakers["w1"]["state"], "closed")

        action = decide_failure_action(
            {"code": "TIMEOUT", "severity": "low", "retryable": True, "retry_after_ms": 100, "remediation": "retry"},
            attempt=3,
            max_retries=2,
            breaker_open=False,
        )
        self.assertTrue(action["send_to_dlq"])
        self.assertEqual(action["action"], "escalate")


class TestEndToEndClosedLoop(unittest.TestCase):
    def test_full_pipeline_surgical_rework_cache_and_dlq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init = init_run(
                root,
                goal="Draft launch brief with verified Q4 stats",
                constraints=["cite sources", "under 200 words"],
                input_refs=["ref_01", "ref_02"],
                budget=12000,
                correlation_id="run_e2e",
            )
            self.assertEqual(init["status"], "initialized")

            routed = route_run(root, "run_e2e", complexity="complex", decider_tokens=200)
            self.assertEqual(routed["tier"], "TIER_3_COMPLEX")
            self.assertEqual(routed["next_role"], "planner")

            # Cycle rejection check
            bad_plan = {
                "plan_id": "plan_bad",
                "goal": "cycle",
                "token_budget": 10000,
                "deadline_ms": 60000,
                "tasks": [
                    {"task_id": "a", "description": "a", "depends_on": ["b"], "constraints": [], "allowed_tools": [], "estimated_tokens": 500},
                    {"task_id": "b", "description": "b", "depends_on": ["a"], "constraints": [], "allowed_tools": [], "estimated_tokens": 500},
                ],
            }
            with self.assertRaises(ValueError):
                register_plan(root, "run_e2e", bad_plan)

            plan = {
                "plan_id": "plan_01",
                "goal": "Draft launch brief with verified Q4 stats",
                "token_budget": 11000,
                "deadline_ms": 180000,
                "tasks": [
                    {
                        "task_id": "t1",
                        "description": "Extract verified Q4 numbers",
                        "depends_on": [],
                        "constraints": ["cite sources"],
                        "allowed_tools": ["read"],
                        "evidence_refs": ["ref_01", "ref_02"],
                        "estimated_tokens": 2000,
                        "priority": "high",
                        "worker_role": "worker_research",
                    },
                    {
                        "task_id": "t2",
                        "description": "Write executive brief from verified numbers",
                        "depends_on": ["t1"],
                        "constraints": ["cite sources", "under 200 words"],
                        "allowed_tools": ["write"],
                        "evidence_refs": ["ref_01", "ref_02"],
                        "estimated_tokens": 2000,
                        "priority": "normal",
                        "worker_role": "worker_writer",
                    },
                ],
            }
            reg = register_plan(root, "run_e2e", plan, planner_tokens=400)
            self.assertEqual(reg["task_count"], 2)

            # Dispatch t1 (t2 must wait because t1 isn't verified yet)
            d1 = dispatch_next(root, "run_e2e", coordinator_tokens=100)
            self.assertTrue(d1["dispatched"])
            self.assertEqual(d1["task_id"], "t1")
            d_blocked = dispatch_next(root, "run_e2e")
            self.assertFalse(d_blocked["dispatched"])

            store = RunStore(root, "run_e2e")
            store.artifacts.put_text("blob://outputs/t1_v1.md", "Q4 revenue: $12M (unverified)")
            cw1 = complete_worker(root, "run_e2e", task_id="t1", artifact_uri="blob://outputs/t1_v1.md", tokens=1200)
            self.assertEqual(cw1["status"], "awaiting_verification")

            # Verifier emits REVISE -> surgical rework only on t1
            v1 = apply_verdict(
                root,
                "run_e2e",
                task_id="t1",
                verdict_obj={
                    "verdict": "REVISE",
                    "score": 0.6,
                    "failed_checks": ["grounding_evidence"],
                    "patch_directives": ["Replace Q4 stat with ref_02 value."],
                },
                tokens=300,
            )
            self.assertEqual(v1["verdict"], "REVISE")
            self.assertEqual(v1["task_status"], "ready")

            # Re-dispatch t1 carries patch_directives
            d1_retry = dispatch_next(root, "run_e2e")
            self.assertEqual(d1_retry["worker_brief"]["patch_directives"], ["Replace Q4 stat with ref_02 value."])

            # Worker leaks a secret accidentally -> strict secret check downgrades PASS to REVISE
            fake_gh = "ghp_" + "B" * 28
            store.artifacts.put_text("blob://outputs/t1_v2.md", f"Q4 revenue matches ref_02. token={fake_gh}")
            complete_worker(root, "run_e2e", task_id="t1", artifact_uri="blob://outputs/t1_v2.md", tokens=800)
            v1_leak = apply_verdict(
                root,
                "run_e2e",
                task_id="t1",
                verdict_obj={"verdict": "PASS", "score": 0.95, "failed_checks": [], "patch_directives": []},
                tokens=200,
            )
            self.assertEqual(v1_leak["verdict"], "REVISE")
            self.assertFalse(v1_leak["secret_scan"]["clean"])

            # Clean fix passes
            dispatch_next(root, "run_e2e")
            store.artifacts.put_text("blob://outputs/t1_v3.md", "Q4 revenue matches ref_02.")
            complete_worker(root, "run_e2e", task_id="t1", artifact_uri="blob://outputs/t1_v3.md", tokens=600)
            v1_pass = apply_verdict(
                root,
                "run_e2e",
                task_id="t1",
                verdict_obj={"verdict": "PASS", "score": 0.98, "failed_checks": [], "patch_directives": []},
                tokens=200,
            )
            self.assertEqual(v1_pass["verdict"], "PASS")

            # Cannot finalize before t2 passes
            with self.assertRaises(ValueError):
                finalize_run(root, "run_e2e")

            # Now t2 unlocks and receives t1's verified artifact URI as input_ref
            d2 = dispatch_next(root, "run_e2e")
            self.assertTrue(d2["dispatched"])
            self.assertEqual(d2["task_id"], "t2")
            self.assertIn("blob://outputs/t1_v3.md", d2["worker_brief"]["input_refs"])

            store.artifacts.put_text("blob://outputs/t2_v1.md", "Executive brief grounded in ref_01 and ref_02.")
            complete_worker(root, "run_e2e", task_id="t2", artifact_uri="blob://outputs/t2_v1.md", tokens=1000)
            v2_pass = apply_verdict(
                root,
                "run_e2e",
                task_id="t2",
                verdict_obj={"verdict": "PASS", "score": 0.96, "failed_checks": [], "patch_directives": []},
                tokens=200,
            )
            self.assertTrue(v2_pass["all_verified"])

            log_heartbeat(root, "run_e2e", "coordinator", "all verified")
            final = finalize_run(root, "run_e2e", decider_tokens=100)
            self.assertEqual(final["status"], "completed")
            self.assertIsNotNone(final["cache_key"])

            # Second identical run hits Tier 1 cache with 0 LLM calls!
            init_run(
                root,
                goal="  draft launch brief with verified Q4 stats ",
                constraints=["under 200 words", "cite sources"],
                input_refs=["ref_02", "ref_01"],
                correlation_id="run_hit",
            )
            hit = route_run(root, "run_hit")
            self.assertEqual(hit["tier"], "TIER_1_CACHE")
            self.assertEqual(hit["llm_calls"], 0)

            status = get_status(root, "run_e2e")
            self.assertEqual(status["status"], "completed")
            self.assertEqual(status["dlq_count"], 0)
            self.assertGreaterEqual(status["event_count"], 10)
            self.assertEqual(len(read_jsonl(store.events_path)), status["event_count"])

    def test_failure_routes_to_dlq_with_causation_trace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="dlq test", correlation_id="run_dlq")
            route_run(root, "run_dlq", complexity="simple")
            register_plan(
                root,
                "run_dlq",
                {
                    "plan_id": "p_dlq",
                    "goal": "dlq test",
                    "token_budget": 10000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "description": "fail permanently",
                            "depends_on": [],
                            "constraints": [],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        }
                    ],
                },
            )
            dispatch_next(root, "run_dlq", agent_id="worker_flaky")
            fail = record_failure(
                root,
                "run_dlq",
                task_id="t1",
                agent_id="worker_flaky",
                error_frame={
                    "code": "PERMISSION_DENIED",
                    "severity": "high",
                    "retryable": False,
                    "retry_after_ms": 0,
                    "remediation": "escalate",
                },
            )
            self.assertIsNotNone(fail["dlq_entry"])
            self.assertTrue(len(fail["dlq_entry"]["causation_trace"]) >= 2)

    def test_cli_smoke_validate_and_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            msg_path = Path(tmp) / "msg.json"
            msg_path.write_text(
                json.dumps(
                    {
                        "protocol_version": "1.0",
                        "message_id": "msg_001",
                        "correlation_id": "run_cli",
                        "causation_id": None,
                        "sender": "user",
                        "recipient": "decider",
                        "type": "command",
                        "timestamp": "2026-12-23T12:00:00Z",
                        "ttl_ms": 30000,
                        "idempotency_key": "k1",
                        "expected_version": 0,
                        "payload": {},
                    }
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "toa.py"), "validate", "--schema", "envelope", "--file", str(msg_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(json.loads(proc.stdout)["valid"])


class TestTwoLaneAdaptiveWIP(unittest.TestCase):
    def test_twelve_independent_workers_dispatch_without_wip3_bottleneck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="12 independent summaries", budget=50000, correlation_id="run_fan12")
            route_run(root, "run_fan12", complexity="complex")
            tasks = [
                {
                    "task_id": f"t{i:02d}",
                    "description": f"Summarize doc {i}",
                    "depends_on": [],
                    "constraints": ["short"],
                    "allowed_tools": ["read"],
                    "estimated_tokens": 500,
                }
                for i in range(1, 14)  # 13 independent tasks; default cap is 12
            ]
            register_plan(
                root,
                "run_fan12",
                {
                    "plan_id": "p_fan12",
                    "goal": "12 independent summaries",
                    "token_budget": 40000,
                    "deadline_ms": 120000,
                    "tasks": tasks,
                },
            )
            dispatched = []
            for _ in range(12):
                res = dispatch_next(root, "run_fan12")
                self.assertTrue(res["dispatched"], f"Expected dispatch to succeed: {res}")
                self.assertEqual(res["lane"], "independent")
                dispatched.append(res["task_id"])
            self.assertEqual(len(dispatched), 12)

            # 13th independent task hits independent_wip_max=12
            blocked = dispatch_next(root, "run_fan12")
            self.assertFalse(blocked["dispatched"])
            self.assertIn("Independent WIP cap reached", blocked["reason"])

            status = get_status(root, "run_fan12")
            self.assertEqual(status["lanes"]["independent"]["active_wip"], 12)
            self.assertEqual(status["lanes"]["shared"]["active_wip"], 0)

    def test_qa_buffer_backpressure_and_shared_resource_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="locks and qa buffer", budget=50000, correlation_id="run_lock")
            route_run(root, "run_lock", complexity="complex")
            tasks = [
                {
                    "task_id": "a_edit_1",
                    "description": "Edit auth.py part 1",
                    "depends_on": [],
                    "constraints": [],
                    "allowed_tools": ["write"],
                    "shared_resources": ["auth.py"],
                    "estimated_tokens": 500,
                    "priority": "high",
                },
                {
                    "task_id": "b_edit_2",
                    "description": "Edit auth.py part 2",
                    "depends_on": [],
                    "constraints": [],
                    "allowed_tools": ["write"],
                    "shared_resources": ["auth.py"],
                    "estimated_tokens": 500,
                    "priority": "high",
                },
                {
                    "task_id": "c_ind_1",
                    "description": "Independent read 1",
                    "depends_on": [],
                    "constraints": [],
                    "allowed_tools": ["read"],
                    "estimated_tokens": 500,
                    "priority": "normal",
                },
            ]
            # Add 5 more independent tasks to test qa_buffer_max=6
            for i in range(2, 8):
                tasks.append(
                    {
                        "task_id": f"c_ind_{i}",
                        "description": f"Independent read {i}",
                        "depends_on": [],
                        "constraints": [],
                        "allowed_tools": ["read"],
                        "estimated_tokens": 500,
                        "priority": "normal",
                    }
                )
            register_plan(
                root,
                "run_lock",
                {
                    "plan_id": "p_lock",
                    "goal": "locks and qa buffer",
                    "token_budget": 40000,
                    "deadline_ms": 120000,
                    "tasks": tasks,
                },
            )

            # First dispatch locks auth.py in shared lane
            d1 = dispatch_next(root, "run_lock")
            self.assertEqual(d1["task_id"], "a_edit_1")
            self.assertEqual(d1["lane"], "shared")

            # Second dispatch SKIPS b_edit_2 (auth.py locked!) and pulls c_ind_1 (no head-of-line blocking!)
            d2 = dispatch_next(root, "run_lock")
            self.assertTrue(d2["dispatched"])
            self.assertEqual(d2["task_id"], "c_ind_1")
            self.assertEqual(d2["lane"], "independent")

            # Explicitly targeting b_edit_2 still reports the shared_resources conflict
            blocked_lock = dispatch_next(root, "run_lock", task_id="b_edit_2")
            self.assertFalse(blocked_lock["dispatched"])
            self.assertIn("auth.py", blocked_lock["reason"])

            # Complete 6 tasks into awaiting_verification -> hits qa_buffer_max=6
            store = RunStore(root, "run_lock")
            for idx in range(1, 6):
                d = dispatch_next(root, "run_lock")
                self.assertTrue(d["dispatched"])
                tid = d["task_id"]
                uri = f"blob://outputs/{tid}.md"
                store.artifacts.put_text(uri, "clean")
                complete_worker(root, "run_lock", task_id=tid, artifact_uri=uri, tokens=100)
            uri1 = "blob://outputs/c_ind_1.md"
            store.artifacts.put_text(uri1, "clean")
            complete_worker(root, "run_lock", task_id="c_ind_1", artifact_uri=uri1, tokens=100)

            # Now awaiting_qa == 6 -> new dispatches pause to protect Verifier Drum
            qa_blocked = dispatch_next(root, "run_lock")
            self.assertFalse(qa_blocked["dispatched"])
            self.assertIn("QA buffer full", qa_blocked["reason"])

    def test_lock_held_through_qa_and_revise_until_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="lock until pass", budget=20000, correlation_id="run_lup")
            route_run(root, "run_lup", complexity="complex")
            register_plan(
                root,
                "run_lup",
                {
                    "plan_id": "p_lup",
                    "goal": "lock until pass",
                    "token_budget": 15000,
                    "deadline_ms": 120000,
                    "tasks": [
                        {
                            "task_id": "edit_1",
                            "description": "First edit to registry.py",
                            "depends_on": [],
                            "constraints": ["no secrets"],
                            "allowed_tools": ["write"],
                            "shared_resources": ["registry.py"],
                            "estimated_tokens": 500,
                            "priority": "normal",
                        },
                        {
                            "task_id": "edit_2",
                            "description": "Second edit to registry.py",
                            "depends_on": [],
                            "constraints": ["no secrets"],
                            "allowed_tools": ["write"],
                            "shared_resources": ["registry.py"],
                            "estimated_tokens": 500,
                            "priority": "high",
                        },
                    ],
                },
            )
            # Explicitly start edit_1 so it holds registry.py
            d1 = dispatch_next(root, "run_lup", task_id="edit_1")
            self.assertTrue(d1["dispatched"])

            # Single-shot submit-worker detects synthetic secret inline!
            dirty_file = root / "dirty.py"
            dirty_file.write_text("KEY = '" + "sk-" + "Z" * 24 + "'\n", encoding="utf-8")
            sub_dirty = submit_worker(
                root,
                "run_lup",
                task_id="edit_1",
                artifact_uri="blob://outputs/edit_1_v1.py",
                file_path=dirty_file,
                tokens=200,
            )
            self.assertEqual(sub_dirty["status"], "awaiting_verification")
            self.assertFalse(sub_dirty["secret_scan"]["clean"])

            # Even though edit_1 is now awaiting_verification (NOT in_progress),
            # edit_2 MUST stay blocked until QA finishes!
            blocked_qa = dispatch_next(root, "run_lup")
            self.assertFalse(blocked_qa["dispatched"])
            self.assertIn("registry.py", blocked_qa["reason"])

            # Verifier downgrades PASS -> REVISE due to secret leak
            rev = apply_verdict(
                root,
                "run_lup",
                task_id="edit_1",
                verdict_obj={"verdict": "PASS", "score": 0.9, "failed_checks": [], "patch_directives": []},
                tokens=100,
            )
            self.assertEqual(rev["verdict"], "REVISE")

            # edit_2 (even with higher priority!) MUST still wait while edit_1 reworks
            blocked_rework = dispatch_next(root, "run_lup", task_id="edit_2")
            self.assertFalse(blocked_rework["dispatched"])
            self.assertIn("registry.py", blocked_rework["reason"])

            # Auto dispatch prioritizes edit_1 for surgical rework and lets it re-acquire its own lock
            d1_retry = dispatch_next(root, "run_lup")
            self.assertTrue(d1_retry["dispatched"])
            self.assertEqual(d1_retry["task_id"], "edit_1")

            clean_file = root / "clean.py"
            clean_file.write_text("register('pricing', fn)\n", encoding="utf-8")
            sub_clean = submit_worker(
                root,
                "run_lup",
                task_id="edit_1",
                artifact_uri="blob://outputs/edit_1_v2.py",
                file_path=clean_file,
                tokens=150,
            )
            self.assertTrue(sub_clean["secret_scan"]["clean"])

            passed = apply_verdict(
                root,
                "run_lup",
                task_id="edit_1",
                verdict_obj={"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []},
                tokens=100,
            )
            self.assertEqual(passed["verdict"], "PASS")

            # NOW edit_2 unlocks immediately!
            d2 = dispatch_next(root, "run_lup")
            self.assertTrue(d2["dispatched"])
            self.assertEqual(d2["task_id"], "edit_2")

    def test_cli_submit_worker_single_shot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"
            init_run(state_dir, goal="cli submit", budget=10000, correlation_id="run_sw")
            route_run(state_dir, "run_sw", complexity="simple")
            register_plan(
                state_dir,
                "run_sw",
                {
                    "plan_id": "p_sw",
                    "goal": "cli submit",
                    "token_budget": 8000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "description": "write output",
                            "depends_on": [],
                            "constraints": ["clean"],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        }
                    ],
                },
            )
            dispatch_next(state_dir, "run_sw")
            out_file = root / "out.md"
            out_file.write_text("Clean verified summary.\n", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "submit-worker",
                    "--run-id",
                    "run_sw",
                    "--task-id",
                    "t1",
                    "--uri",
                    "blob://outputs/t1.md",
                    "--file",
                    str(out_file),
                    "--tokens",
                    "123",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # Default output is single-line compact token-diet JSON
            self.assertEqual(len(proc.stdout.strip().splitlines()), 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "awaiting_verification")
            self.assertTrue(payload["clean"])
            self.assertEqual(payload["handoff"]["ref"], "blob://outputs/t1.md")
            self.assertEqual(payload["worker_tok"], 123)

            # --verbose restores full pretty-printed telemetry
            init_run(state_dir, goal="cli verbose", budget=10000, correlation_id="run_sw_v")
            route_run(state_dir, "run_sw_v", complexity="simple")
            register_plan(
                state_dir,
                "run_sw_v",
                {
                    "plan_id": "p_sw_v",
                    "goal": "cli verbose",
                    "token_budget": 8000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "description": "write output",
                            "depends_on": [],
                            "constraints": ["clean"],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        }
                    ],
                },
            )
            dispatch_next(state_dir, "run_sw_v")
            vproc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "--verbose",
                    "submit-worker",
                    "--run-id",
                    "run_sw_v",
                    "--task-id",
                    "t1",
                    "--uri",
                    "blob://outputs/t1.md",
                    "--file",
                    str(out_file),
                    "--tokens",
                    "123",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(vproc.returncode, 0, vproc.stderr)
            self.assertGreater(len(vproc.stdout.strip().splitlines()), 1)
            vpayload = json.loads(vproc.stdout)
            self.assertEqual(vpayload["verifier_handoff"]["candidate_output_ref"], "blob://outputs/t1.md")
            self.assertEqual(vpayload["budget"]["spend_by_role"]["worker"], 123)
            self.assertLess(len(proc.stdout), len(vproc.stdout))

    def test_token_diet_auto_tier2_and_cli_savings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1-4 tasks auto-routes to TIER_2_SIMPLE (skipping Planner)
            init_run(root, goal="small 4-task run", budget=12000, correlation_id="run_t2_4")
            r4 = route_run(root, "run_t2_4", complexity="auto", task_count=4, estimated_tokens=4000)
            self.assertEqual(r4["tier"], "TIER_2_SIMPLE")
            self.assertEqual(r4["next_role"], "coordinator")

            # 5 tasks auto-routes to TIER_3_COMPLEX (invoking Planner)
            init_run(root, goal="larger 5-task run", budget=12000, correlation_id="run_t3_5")
            r5 = route_run(root, "run_t3_5", complexity="auto", task_count=5, estimated_tokens=4000)
            self.assertEqual(r5["tier"], "TIER_3_COMPLEX")
            self.assertEqual(r5["next_role"], "planner")

            # Compare compact CLI stdout vs --verbose across a full 5-task run
            plan_path = root / "plan.json"
            out_file = root / "out.py"
            ver_file = root / "ver.json"
            out_file.write_text("x = 1\n", encoding="utf-8")
            ver_file.write_text(
                json.dumps({"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []}),
                encoding="utf-8",
            )
            plan_path.write_text(
                json.dumps(
                    {
                        "plan_id": "p_diet",
                        "goal": "build helpers",
                        "token_budget": 15000,
                        "deadline_ms": 120000,
                        "tasks": [
                            {
                                "task_id": f"t{i}",
                                "description": f"task {i}",
                                "depends_on": [],
                                "constraints": ["clean"],
                                "allowed_tools": ["write_to_file"],
                                "estimated_tokens": 800,
                                "lane": "independent",
                            }
                            for i in range(1, 5)
                        ]
                        + [
                            {
                                "task_id": "t5",
                                "description": "register all",
                                "depends_on": ["t1", "t2", "t3", "t4"],
                                "constraints": ["preserve all"],
                                "allowed_tools": ["replace_file_content"],
                                "shared_resources": ["registry.py"],
                                "estimated_tokens": 800,
                                "lane": "shared",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            def run_lifecycle(verbose: bool) -> int:
                sdir = root / ("verbose" if verbose else "compact")
                rid = "run_v" if verbose else "run_c"
                base = [sys.executable, str(REPO_ROOT / "scripts" / "toa.py"), "--state-dir", str(sdir)]
                if verbose:
                    base.append("--verbose")
                total_chars = 0
                cmds = [
                    ["init", "--run-id", rid, "--goal", "build helpers", "--budget", "20000"],
                    ["route", "--run-id", rid, "--complexity", "auto", "--tasks", "5"],
                    ["plan", "--run-id", rid, "--file", str(plan_path)],
                ]
                for c in cmds:
                    p = subprocess.run(base + c, capture_output=True, text=True, check=True)
                    total_chars += len(p.stdout)
                for tid in ("t1", "t2", "t3", "t4", "t5"):
                    for c in (
                        ["dispatch", "--run-id", rid],
                        ["submit-worker", "--run-id", rid, "--task-id", tid, "--uri", f"blob://outputs/{tid}.py", "--file", str(out_file), "--tokens", "400"],
                        ["verify", "--run-id", rid, "--task-id", tid, "--file", str(ver_file), "--tokens", "100"],
                    ):
                        p = subprocess.run(base + c, capture_output=True, text=True, check=True)
                        total_chars += len(p.stdout)
                p = subprocess.run(base + ["finalize", "--run-id", rid], capture_output=True, text=True, check=True)
                total_chars += len(p.stdout)
                return total_chars

            compact_chars = run_lifecycle(verbose=False)
            verbose_chars = run_lifecycle(verbose=True)
            reduction = 1.0 - (compact_chars / verbose_chars)
            self.assertGreaterEqual(
                reduction,
                0.70,
                f"Expected >=70% compact CLI savings, got {reduction:.1%} ({compact_chars} vs {verbose_chars})",
            )


class TestIntegrityRegressions(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.root = self.dir / "state"
        repo = Path(__file__).resolve().parent.parent
        self.plan = json.loads((repo / "examples/document-review/plan.json").read_text())

    def _start(self, run_id, goal, ids=("t1",), refs=()):
        init_run(self.root, goal=goal, correlation_id=run_id, input_refs=list(refs))
        route_run(self.root, run_id, complexity="complex")
        base = self.plan["tasks"][0]
        tasks = [
            {**base, "task_id": i, "description": f"{goal} {i}", "depends_on": [],
             "shared_resources": [], "lane": "independent", "input_refs": []}
            for i in ids
        ]
        register_plan(self.root, run_id, {**self.plan, "tasks": tasks}, use_subtask_cache=False)

    def _submit(self, run_id, tid, uri):
        out = self.dir / "out.txt"
        out.write_text(f"output {tid}")
        dispatch_next(self.root, run_id, task_id=tid)
        submit_worker(self.root, run_id, task_id=tid, artifact_uri=uri, file_path=out)

    def _pass(self, run_id, tid):
        verdict = {
            "verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": [],
            "gates": {"requirement_coverage": True, "grounding_evidence": True,
                      "quality_safety": True, "token_efficiency": True},
        }
        apply_verdict(self.root, run_id, task_id=tid, verdict_obj=verdict, cache_subtasks=False)

    def test_artifact_cannot_be_replaced(self) -> None:
        self._start("a", "goal a", ids=("t1", "t2"))
        self._submit("a", "t1", "blob://o/x.md")
        self._pass("a", "t1")
        with self.assertRaises(ValueError):
            self._submit("a", "t2", "blob://o/x.md")
        RunStore(self.root, "a").artifacts.put_bytes("blob://o/x.md", b"tampered")
        submit_out = self.dir / "out.txt"
        submit_worker(self.root, "a", task_id="t2", artifact_uri="blob://o/y.md", file_path=submit_out)
        self._pass("a", "t2")
        with self.assertRaisesRegex(ValueError, "changed after verification"):
            finalize_run(self.root, "a")

    def test_cache_hit_artifacts_are_readable_in_new_run(self) -> None:
        self._start("a", "goal a")
        self._submit("a", "t1", "blob://o/x.md")
        self._pass("a", "t1")
        finalize_run(self.root, "a")
        init_run(self.root, goal="goal a", correlation_id="b")
        self.assertEqual(route_run(self.root, "b")["tier"], "TIER_1_CACHE")
        self.assertEqual(RunStore(self.root, "b").artifacts.get_text("blob://o/x.md"), "output t1")

    def test_changed_inputs_miss_the_cache(self) -> None:
        folder = self.dir / "src"
        folder.mkdir()
        for name, when in (("mid", "before"), ("late", "after")):
            (folder / "f").write_text("v1")
            self._start(name, name, refs=[str(folder)])
            self._submit(name, "t1", "blob://o/x.md")
            self._pass(name, "t1")
            if when == "before":
                (folder / "f").write_text("v2")
            finalize_run(self.root, name)
            if when == "after":
                (folder / "f").write_text("v2")
            init_run(self.root, goal=name, correlation_id=f"{name}2", input_refs=[str(folder)])
            self.assertNotEqual(route_run(self.root, f"{name}2")["tier"], "TIER_1_CACHE")

    def test_scanner_catches_prefixed_and_quoted_names(self) -> None:
        for text in (
            "DB_PASSWORD=" + "x" * 16,
            "OPENAI_API_KEY=" + "a1" * 10,
            '{"password": "' + "x" * 16 + '"}',
            "AWS_SECRET_ACCESS_KEY=" + "b2" * 20,
        ):
            self.assertFalse(scan_text(text)["clean"], text)

    def test_verified_task_cannot_be_failed(self) -> None:
        self._start("a", "goal a")
        self._submit("a", "t1", "blob://o/x.md")
        self._pass("a", "t1")
        frame = {"code": "TOOL_FAILURE", "severity": "low", "retryable": True,
                 "retry_after_ms": 0, "remediation": "retry", "message": "late"}
        with self.assertRaises(ValueError):
            record_failure(self.root, "a", task_id="t1", agent_id="z", error_frame=frame)


class TestQuickWinsAndTemplates(unittest.TestCase):
    def test_tier1_cache_invalidates_when_referenced_file_changes_or_disappears(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "metrics.txt"
            src.write_text("Revenue Q4: 100M\n", encoding="utf-8")

            cache = Tier1Cache(root)
            cache.put(
                "Summarize Q4",
                {"summary": "100M"},
                constraints=["cite"],
                input_refs=[str(src)],
                ttl_ms=60_000,
                source_run_id="r1",
            )
            # Hit when unchanged
            hit = cache.get("Summarize Q4", ["cite"], [str(src)])
            self.assertIsNotNone(hit)
            self.assertEqual(hit["result"]["summary"], "100M")

            # Modify file -> automatic invalidation (miss)
            src.write_text("Revenue Q4: 120M\n", encoding="utf-8")
            self.assertIsNone(cache.get("Summarize Q4", ["cite"], [str(src)]))

            # Re-store then delete file -> automatic invalidation (miss)
            cache.put(
                "Summarize Q4",
                {"summary": "120M"},
                constraints=["cite"],
                input_refs=[str(src)],
                ttl_ms=60_000,
                source_run_id="r2",
            )
            self.assertIsNotNone(cache.get("Summarize Q4", ["cite"], [str(src)]))
            src.unlink()
            self.assertIsNone(cache.get("Summarize Q4", ["cite"], [str(src)]))

    def test_auto_token_counting_tracks_exact_vs_estimated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"
            init_run(state_dir, goal="auto tokens", budget=10000, correlation_id="run_tok")
            route_run(state_dir, "run_tok", complexity="simple")
            register_plan(
                state_dir,
                "run_tok",
                {
                    "plan_id": "p_tok",
                    "goal": "auto tokens",
                    "token_budget": 8000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t_est",
                            "description": "estimated task",
                            "depends_on": [],
                            "constraints": [],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        },
                        {
                            "task_id": "t_exact",
                            "description": "exact task",
                            "depends_on": [],
                            "constraints": [],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        },
                    ],
                },
            )
            dispatch_next(state_dir, "run_tok", task_id="t_est")
            f1 = root / "out1.txt"
            f1.write_text("A" * 400, encoding="utf-8")  # brief ("estimated task ") + 400 chars = 415 -> ceil(415/4) = 104
            sub_est = submit_worker(
                state_dir,
                "run_tok",
                task_id="t_est",
                artifact_uri="blob://outputs/t_est.txt",
                file_path=f1,
                tokens=None,
            )
            self.assertEqual(sub_est["tokens_source"], "estimated")
            self.assertEqual(sub_est["tokens_used"], 104)

            ver_est = apply_verdict(
                state_dir,
                "run_tok",
                task_id="t_est",
                verdict_obj={"verdict": "PASS", "score": 0.95, "failed_checks": [], "patch_directives": []},
                tokens=None,
            )
            self.assertEqual(ver_est["tokens_source"], "estimated")
            self.assertGreater(ver_est["tokens_used"], 0)

            dispatch_next(state_dir, "run_tok", task_id="t_exact")
            f2 = root / "out2.txt"
            f2.write_text("Exact output.", encoding="utf-8")
            sub_ex = submit_worker(
                state_dir,
                "run_tok",
                task_id="t_exact",
                artifact_uri="blob://outputs/t_exact.txt",
                file_path=f2,
                tokens=123,
            )
            self.assertEqual(sub_ex["tokens_source"], "exact")
            self.assertEqual(sub_ex["tokens_used"], 123)

            status = get_status(state_dir, "run_tok")
            self.assertEqual(status["spend_sources"]["exact"], 123)
            self.assertEqual(status["spend_sources"]["estimated"], 104 + ver_est["tokens_used"])

    def test_partial_subtask_cache_reuse_and_upstream_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"
            src = root / "source.txt"
            src.write_text("Q4 facts v1\n", encoding="utf-8")

            def make_plan(t2_desc: str) -> dict:
                return {
                    "plan_id": "p_sub",
                    "goal": "partial cache",
                    "token_budget": 12000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "description": "Extract facts",
                            "depends_on": [],
                            "constraints": ["factual"],
                            "allowed_tools": [],
                            "input_refs": [str(src)],
                            "estimated_tokens": 600,
                        },
                        {
                            "task_id": "t2",
                            "description": t2_desc,
                            "depends_on": ["t1"],
                            "constraints": ["concise"],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        },
                    ],
                }

            # Run 1: execute both t1 and t2 -> both cached
            init_run(state_dir, goal="partial cache", budget=15000, correlation_id="r_sub_1")
            route_run(state_dir, "r_sub_1", complexity="simple")
            register_plan(state_dir, "r_sub_1", make_plan("Write short brief"))
            dispatch_next(state_dir, "r_sub_1", task_id="t1")
            out1 = root / "t1.md"
            out1.write_text("Extracted fact: 42\n", encoding="utf-8")
            submit_worker(state_dir, "r_sub_1", task_id="t1", artifact_uri="blob://outputs/t1.md", file_path=out1, tokens=350)
            v1 = apply_verdict(
                state_dir,
                "r_sub_1",
                task_id="t1",
                verdict_obj={"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []},
                tokens=80,
            )
            self.assertIsNotNone(v1["subtask_cache_key"])

            dispatch_next(state_dir, "r_sub_1", task_id="t2")
            out2 = root / "t2.md"
            out2.write_text("Short brief: 42.\n", encoding="utf-8")
            submit_worker(state_dir, "r_sub_1", task_id="t2", artifact_uri="blob://outputs/t2.md", file_path=out2, tokens=250)
            apply_verdict(
                state_dir,
                "r_sub_1",
                task_id="t2",
                verdict_obj={"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []},
                tokens=60,
            )
            finalize_run(state_dir, "r_sub_1")

            # Run 2: t1 unchanged, t2 changed -> t1 reused immediately, only t2 dispatched!
            init_run(state_dir, goal="partial cache v2", budget=15000, correlation_id="r_sub_2")
            route_run(state_dir, "r_sub_2", complexity="simple")
            reg2 = register_plan(state_dir, "r_sub_2", make_plan("Write executive memo"))
            self.assertEqual(reg2["cached_tasks"], ["t1"])
            self.assertGreater(reg2["cache_tokens_saved"], 0)
            d_next = dispatch_next(state_dir, "r_sub_2")
            self.assertTrue(d_next["dispatched"])
            self.assertEqual(d_next["task_id"], "t2")

            # Run 3: modify source.txt -> BOTH t1 and downstream t2 invalidate!
            src.write_text("Q4 facts v2 (updated)\n", encoding="utf-8")
            init_run(state_dir, goal="partial cache v3", budget=15000, correlation_id="r_sub_3")
            route_run(state_dir, "r_sub_3", complexity="simple")
            reg3 = register_plan(state_dir, "r_sub_3", make_plan("Write short brief"))
            self.assertEqual(reg3["cached_tasks"], [])
            self.assertEqual(reg3["cache_tokens_saved"], 0)
            d3 = dispatch_next(state_dir, "r_sub_3")
            self.assertTrue(d3["dispatched"])
            self.assertEqual(d3["task_id"], "t1")

    def test_html_report_generation_and_xss_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"
            evil_goal = "Check <script>alert('xss')</script> safety"
            init_run(state_dir, goal=evil_goal, budget=10000, correlation_id="run_rep")
            route_run(state_dir, "run_rep", complexity="simple")
            register_plan(
                state_dir,
                "run_rep",
                {
                    "plan_id": "p_rep",
                    "goal": evil_goal,
                    "token_budget": 8000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "description": "Scan <b>markup</b> & report",
                            "depends_on": [],
                            "constraints": ["safe"],
                            "allowed_tools": [],
                            "estimated_tokens": 400,
                        }
                    ],
                },
            )
            dispatch_next(state_dir, "run_rep")
            f = root / "out.md"
            f.write_text("All clear.\n", encoding="utf-8")
            submit_worker(state_dir, "run_rep", task_id="t1", artifact_uri="blob://outputs/t1.md", file_path=f)
            apply_verdict(
                state_dir,
                "run_rep",
                task_id="t1",
                verdict_obj={"verdict": "PASS", "score": 0.99, "failed_checks": [], "patch_directives": []},
            )
            finalize_run(state_dir, "run_rep")

            out_html = root / "summary.html"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "report",
                    "--run-id",
                    "run_rep",
                    "--out",
                    str(out_html),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(out_html.exists())
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("Tasks Verified", html_text)
            self.assertIn("t1", html_text)
            self.assertNotIn("<script>alert('xss')</script>", html_text)
            self.assertIn("&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;", html_text)
            self.assertIn("&lt;b&gt;markup&lt;/b&gt;", html_text)

            # Default output path works via Python API too
            res = write_run_report(state_dir, "run_rep")
            self.assertTrue(Path(res["report_path"]).exists())

    def test_starter_templates_validate_against_schemas(self) -> None:
        examples_dir = REPO_ROOT / "examples"
        template_names = ("research-and-cite", "safe-code-change", "document-review")
        for name in template_names:
            tdir = examples_dir / name
            self.assertTrue(tdir.is_dir(), f"Missing template dir: {tdir}")
            plan = json.loads((tdir / "plan.json").read_text(encoding="utf-8"))
            verdict = json.loads((tdir / "sample_verdict.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_instance("plan", plan), [], f"Invalid plan in {name}")
            self.assertEqual(validate_instance("verifier", verdict), [], f"Invalid sample_verdict in {name}")

    def test_quiet_mode_trims_echoes_and_preserves_safety_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"
            plan_path = root / "plan.json"
            long_desc = "Verify quarterly revenue figures, check citations, and ensure zero leaked credentials across all sections."
            constraints = ["under 150 words", "final figures only", "no secrets", "cite sources"]
            plan_path.write_text(
                json.dumps(
                    {
                        "plan_id": "p_quiet",
                        "goal": "quiet test",
                        "token_budget": 10000,
                        "deadline_ms": 60000,
                        "tasks": [
                            {
                                "task_id": "t1",
                                "description": long_desc,
                                "depends_on": [],
                                "constraints": constraints,
                                "allowed_tools": [],
                                "estimated_tokens": 500,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            def cli(args: list[str], *, quiet: bool = False) -> tuple[str, dict]:
                cmd = [sys.executable, str(REPO_ROOT / "scripts" / "toa.py"), "--state-dir", str(state_dir)]
                if quiet:
                    cmd.append("--quiet")
                proc = subprocess.run(cmd + args, capture_output=True, text=True, check=True)
                return proc.stdout.strip(), json.loads(proc.stdout)

            cli(["init", "--run-id", "rq", "--goal", "quiet test", "--budget", "12000"], quiet=True)
            cli(["route", "--run-id", "rq", "--complexity", "auto", "--tasks", "1"], quiet=True)
            cli(["plan", "--run-id", "rq", "--file", str(plan_path)], quiet=True)

            # Default dispatch keeps full brief; --quiet drops echoed description/constraints
            cli(["init", "--run-id", "rd", "--goal", "default test", "--budget", "12000"])
            cli(["route", "--run-id", "rd", "--complexity", "auto", "--tasks", "1"])
            cli(["plan", "--run-id", "rd", "--file", str(plan_path)])
            d_def_raw, d_def = cli(["dispatch", "--run-id", "rd"])
            d_qui_raw, d_qui = cli(["dispatch", "--run-id", "rq"], quiet=True)
            self.assertIn("brief", d_def)
            self.assertNotIn("brief", d_qui)
            self.assertLess(len(d_qui_raw), len(d_def_raw) * 0.5)

            # Secret leak findings MUST still appear in --quiet mode!
            dirty = root / "dirty.txt"
            dirty.write_text("TOKEN=" + "sk-" + "Q" * 24 + "\n", encoding="utf-8")
            _, s_qui = cli(
                ["submit-worker", "--run-id", "rq", "--task-id", "t1", "--uri", "blob://o/t1.txt", "--file", str(dirty)],
                quiet=True,
            )
            self.assertFalse(s_qui["clean"])
            self.assertTrue(len(s_qui["findings"]) >= 1)

            # REVISE patch_directives MUST still appear on rework dispatch in --quiet mode!
            rev_file = root / "rev.json"
            rev_file.write_text(
                json.dumps(
                    {
                        "verdict": "REVISE",
                        "score": 0.4,
                        "failed_checks": ["secret_leak"],
                        "patch_directives": ["Remove leaked API key on line 1"],
                    }
                ),
                encoding="utf-8",
            )
            _, v_qui = cli(["verify", "--run-id", "rq", "--task-id", "t1", "--file", str(rev_file)], quiet=True)
            self.assertEqual(v_qui["verdict"], "REVISE")
            self.assertFalse(v_qui["secret_clean"])
            _, dr_qui = cli(["dispatch", "--run-id", "rq"], quiet=True)
            self.assertEqual(dr_qui["patch_directives"], ["Remove leaked API key on line 1"])


class TestProductionHardeningAndRunner(unittest.TestCase):
    def test_concurrent_event_ids_and_idempotency_dedup(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="concurrency", budget=10000, correlation_id="run_conc")
            store = RunStore(root, "run_conc")

            def emit_one(i: int) -> str:
                return store.append_event("agent.heartbeat", f"w_{i}", {"i": i})["event_id"]

            with ThreadPoolExecutor(max_workers=8) as pool:
                ids = list(pool.map(emit_one, range(16)))
            self.assertEqual(len(set(ids)), 16, f"Duplicate event IDs found: {ids}")

            m1 = store.append_message(
                sender="decider",
                recipient="coordinator",
                msg_type="command",
                payload={"x": 1},
                idempotency_key="dup_key_1",
                expected_version=0,
            )
            m2 = store.append_message(
                sender="decider",
                recipient="coordinator",
                msg_type="command",
                payload={"x": 999},
                idempotency_key="dup_key_1",
                expected_version=0,
            )
            self.assertEqual(m1["message_id"], m2["message_id"])
            all_msgs = read_jsonl(store.messages_path)
            self.assertEqual(sum(1 for m in all_msgs if m["idempotency_key"] == "dup_key_1"), 1)

    def test_version_conflict_leaves_no_ghost_messages_or_dlq(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="no ghosts", budget=10000, correlation_id="run_ghost")
            route_run(root, "run_ghost", complexity="simple")
            store = RunStore(root, "run_ghost")
            register_plan(
                root,
                "run_ghost",
                {
                    "plan_id": "p_ghost",
                    "goal": "no ghosts",
                    "token_budget": 8000,
                    "deadline_ms": 60000,
                    "tasks": [
                        {
                            "task_id": "t1",
                            "description": "run task",
                            "depends_on": [],
                            "constraints": [],
                            "allowed_tools": [],
                            "estimated_tokens": 500,
                        }
                    ],
                },
            )
            dispatch_next(root, "run_ghost")
            before_msgs = len(read_jsonl(store.messages_path))
            before_dlq = len(read_jsonl(store.dlq_path))

            with self.assertRaises(VersionConflictError):
                record_failure(
                    root,
                    "run_ghost",
                    task_id="t1",
                    agent_id="worker_t1",
                    error_frame={
                        "code": "PERMISSION_DENIED",
                        "severity": "high",
                        "retryable": False,
                        "retry_after_ms": 0,
                        "remediation": "escalate",
                    },
                    expected_version=0,  # stale version!
                )
            self.assertEqual(len(read_jsonl(store.messages_path)), before_msgs)
            self.assertEqual(len(read_jsonl(store.dlq_path)), before_dlq)

    def test_expanded_secret_scanner_and_redact_cli(self) -> None:
        from scripts.hygiene import redact_text

        samples = [
            "stripe=" + "sk_live_" + "A1b2C3d4E5f6G7h8I9j0",
            "db=" + "postgres://admin:supersecretpass@db.example.com:5432/app",
            "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF1234567890",
            "sg=" + "SG." + "a1B2c3D4e5F6g7H8" + "." + "z9Y8x7W6v5U4t3S2r1Q0p9",
            "tw=SK" + "a1b2c3d4" * 4,
        ]
        for s in samples:
            self.assertFalse(scan_text(s)["clean"], f"Missed secret: {s[:16]}...")
            cleaned, count = redact_text(s)
            self.assertGreaterEqual(count, 1)
            self.assertIn("[REDACTED:", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            raw_file = Path(tmp) / "notes.txt"
            out_file = Path(tmp) / "clean.txt"
            raw_file.write_text("Hello world\n" + samples[0] + "\n", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "scripts" / "toa.py"), "redact", "--file", str(raw_file), "--out", str(out_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            res = json.loads(proc.stdout)
            self.assertGreaterEqual(res["redacted_count"], 1)
            cleaned_text = out_file.read_text(encoding="utf-8")
            self.assertIn("Hello world", cleaned_text)
            self.assertTrue(scan_text(cleaned_text)["clean"])

    def test_usd_cost_tracking_and_cache_savings(self) -> None:
        from scripts.pricing import estimate_cost_usd
        from scripts.runtime import record_token_io

        # gemini-2.5-flash: $0.30/1M in, $2.50/1M out
        cost = estimate_cost_usd(1_000_000, 100_000, "gemini-2.5-flash", load_defaults()["model_pricing_usd_per_1m"])
        self.assertAlmostEqual(cost, 0.55, places=6)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_run(root, goal="cost tracking", budget=20000, correlation_id="run_cost")
            summary = record_token_io(root, "run_cost", input_tokens=10_000, output_tokens=2_000, model="gemini-2.5-flash")
            self.assertAlmostEqual(summary["cost_usd"], 0.008, places=6)
            self.assertEqual(summary["cost_basis"], "exact_io")
            status = get_status(root, "run_cost")
            self.assertEqual(status["cost"]["model"], "gemini-2.5-flash")
            self.assertAlmostEqual(status["cost"]["cost_usd"], 0.008, places=6)

    def test_one_command_run_mock_cold_warm_invalidate_and_tier3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"
            src = root / "memo.txt"
            src.write_text("Q4 revenue $2.1M. Launch Feb 3, 2027.\n", encoding="utf-8")
            rep_html = root / "run_report.html"

            # 1. Cold run (Tier 2)
            p1 = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "run",
                    "--goal",
                    "Summarize Q4 launch memo",
                    "--input-files",
                    str(src),
                    "--report",
                    str(rep_html),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            r1 = json.loads(p1.stdout)
            self.assertEqual(r1["status"], "completed")
            self.assertFalse(r1["cache_hit"])
            self.assertEqual(r1["tier"], "TIER_2_SIMPLE")
            self.assertGreater(r1["tokens"], 0)
            self.assertIn("Model Cost (USD)", rep_html.read_text(encoding="utf-8"))

            # 2. Exact repeat -> Tier 1 cache hit (0 AI calls, 0 tokens!)
            p2 = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "run",
                    "--goal",
                    "Summarize Q4 launch memo",
                    "--input-files",
                    str(src),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            r2 = json.loads(p2.stdout)
            self.assertTrue(r2["cache_hit"])
            self.assertEqual(r2["llm_calls"], 0)
            self.assertEqual(r2["tokens"], 0)
            self.assertIn("Q4 revenue", r2["output"])

            # 3. Edit source file -> automatic cache invalidation!
            src.write_text("Q4 revenue $2.4M. Launch Feb 10, 2027.\n", encoding="utf-8")
            p3 = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "run",
                    "--goal",
                    "Summarize Q4 launch memo",
                    "--input-files",
                    str(src),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p3.returncode, 0, p3.stderr)
            r3 = json.loads(p3.stdout)
            self.assertFalse(r3["cache_hit"])
            self.assertIn("2.4M", r3["output"])

            # 4. Tier 3 multi-step run (invokes Planner -> Workers -> Verifier -> Decider)
            p4 = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "toa.py"),
                    "--state-dir",
                    str(state_dir),
                    "run",
                    "--goal",
                    "Deep Q4 audit",
                    "--tasks",
                    "5",
                    "--context",
                    "Revenue closed at $2.4M across 15,200 users.",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p4.returncode, 0, p4.stderr)
            r4 = json.loads(p4.stdout)
            self.assertEqual(r4["tier"], "TIER_3_COMPLEX")
            self.assertEqual(r4["status"], "completed")
            self.assertGreaterEqual(r4["llm_calls"], 4)

    def test_runner_passes_upstream_output_and_scopes_files(self) -> None:
        from scripts.runner import execute_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fa = root / "alpha.txt"
            fb = root / "beta.txt"
            fa.write_text("ONLY_ALPHA_TOKEN_111\n", encoding="utf-8")
            fb.write_text("ONLY_BETA_TOKEN_222\n", encoding="utf-8")
            seen_prompts: dict[str, str] = {}

            def scoped_llm(prompt: str, system: str, json_mode: bool, max_tokens: int):
                if "TOA Planner" in system:
                    return (
                        json.dumps({
                            "subtasks": [
                                {"id": "t1", "description": "Read alpha", "depends_on": [], "input_refs": [str(fa)]},
                                {"id": "t2", "description": "Read beta", "depends_on": [], "input_refs": [str(fb)]},
                                {"id": "t3", "description": "Summarize alpha result", "depends_on": ["t1"], "input_refs": [str(fa)]},
                            ]
                        }),
                        50,
                        40,
                        "mock",
                    )
                if "TOA Verifier" in system:
                    if "Task: t1\n" in prompt:
                        seen_prompts["verify_t1"] = prompt
                    elif "Task: t2\n" in prompt:
                        seen_prompts["verify_t2"] = prompt
                    return (json.dumps({"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []}), 30, 15, "mock")
                if "TOA Decider" in system:
                    return ("FINAL_COMBINED_OK", 40, 10, "mock")
                if "SUBTASK: Read alpha" in prompt:
                    seen_prompts["t1"] = prompt
                    return ("UPSTREAM_ALPHA_PAYLOAD_999", 20, 10, "mock")
                if "SUBTASK: Read beta" in prompt:
                    seen_prompts["t2"] = prompt
                    return ("BETA_RESULT_888", 20, 10, "mock")
                if "SUBTASK: Summarize alpha result" in prompt:
                    seen_prompts["t3"] = prompt
                    return ("FINAL_FROM_T1", 25, 10, "mock")
                raise AssertionError(f"Unexpected prompt: {prompt[:80]}")

            res = execute_run(
                root / ".toa",
                goal="Scoped multi-file run",
                input_files=[str(fa), str(fb)],
                complexity="complex",
                provider_fn=scoped_llm,
                use_subtask_cache=False,
            )
            self.assertEqual(res["status"], "completed")
            # Real scoped context isolation (no full-context dumping!)
            self.assertIn("ONLY_ALPHA_TOKEN_111", seen_prompts["t1"])
            self.assertNotIn("ONLY_BETA_TOKEN_222", seen_prompts["t1"])
            self.assertIn("ONLY_BETA_TOKEN_222", seen_prompts["t2"])
            self.assertNotIn("ONLY_ALPHA_TOKEN_111", seen_prompts["t2"])
            self.assertNotIn("ONLY_BETA_TOKEN_222", seen_prompts["verify_t1"])
            self.assertNotIn("ONLY_ALPHA_TOKEN_111", seen_prompts["verify_t2"])
            # Real upstream handoff (step 3 MUST receive step 1's verified output!)
            self.assertIn("UPSTREAM_ALPHA_PAYLOAD_999", seen_prompts["t3"])

    def test_runner_executes_independent_tasks_in_parallel(self) -> None:
        import threading
        from scripts.runner import execute_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            barrier = threading.Barrier(2, timeout=5.0)

            def parallel_llm(prompt: str, system: str, json_mode: bool, max_tokens: int):
                if "TOA Planner" in system:
                    return (
                        json.dumps({
                            "subtasks": [
                                {"id": "p1", "description": "Parallel job 1", "depends_on": []},
                                {"id": "p2", "description": "Parallel job 2", "depends_on": []},
                            ]
                        }),
                        20,
                        20,
                        "mock",
                    )
                if "TOA Verifier" in system:
                    return (json.dumps({"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []}), 10, 5, "mock")
                if "TOA Decider" in system:
                    return ("PAR_DONE", 15, 5, "mock")
                if "Parallel job 1" in prompt or "Parallel job 2" in prompt:
                    # Both workers MUST be executing simultaneously to pass the barrier!
                    barrier.wait()
                    return ("ok", 10, 5, "mock")
                raise AssertionError(prompt[:80])

            res = execute_run(
                root / ".toa",
                goal="True parallel check",
                complexity="complex",
                provider_fn=parallel_llm,
                use_subtask_cache=False,
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["output"], "PAR_DONE")

    def test_runner_error_retry_dlq_and_resume_skips_verified(self) -> None:
        from scripts.runner import execute_run, resume_run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / ".toa"

            # A) Transient HTTP 429 retries cleanly and succeeds!
            attempts = {"t1": 0}

            def flaky_llm(prompt: str, system: str, json_mode: bool, max_tokens: int):
                if "TOA Verifier" in system:
                    return (json.dumps({"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []}), 10, 5, "mock")
                attempts["t1"] += 1
                if attempts["t1"] == 1:
                    raise RuntimeError("Provider HTTP 429: rate limit")
                return ("RECOVERED_OK", 10, 5, "mock")

            r_ok = execute_run(state_dir, goal="retry test", provider_fn=flaky_llm, run_id="run_flaky")
            self.assertEqual(r_ok["status"], "completed")
            self.assertEqual(attempts["t1"], 2)

            # B) Non-retryable HTTP 401 routes straight to DLQ cleanly (no finalize crash!)
            def auth_fail_llm(prompt: str, system: str, json_mode: bool, max_tokens: int):
                raise RuntimeError("Provider HTTP 401: invalid API key")

            r_esc = execute_run(state_dir, goal="auth fail test", provider_fn=auth_fail_llm, run_id="run_auth")
            self.assertEqual(r_esc["status"], "escalated")
            self.assertEqual(r_esc["dlq_count"], 1)
            self.assertEqual(r_esc["failed_tasks"], ["t1"])

            # C) Resume skips already-verified t1 and completes interrupted t2!
            init_run(state_dir, goal="resume test", budget=20000, correlation_id="run_res")
            route_run(state_dir, "run_res", complexity="complex")
            register_plan(
                state_dir,
                "run_res",
                {
                    "plan_id": "p_res",
                    "goal": "resume test",
                    "token_budget": 15000,
                    "deadline_ms": 120000,
                    "tasks": [
                        {"task_id": "t1", "description": "Already done", "depends_on": [], "constraints": [], "allowed_tools": [], "estimated_tokens": 300},
                        {"task_id": "t2", "description": "Interrupted task", "depends_on": ["t1"], "constraints": [], "allowed_tools": [], "estimated_tokens": 300},
                    ],
                },
                use_subtask_cache=False,
            )
            store = RunStore(state_dir, "run_res")
            dispatch_next(state_dir, "run_res", task_id="t1")
            f1 = root / "t1.txt"
            f1.write_text("VERIFIED_T1_DATA", encoding="utf-8")
            submit_worker(state_dir, "run_res", task_id="t1", artifact_uri="blob://outputs/t1.txt", file_path=f1, tokens=50)
            apply_verdict(
                state_dir,
                "run_res",
                task_id="t1",
                verdict_obj={"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []},
                tokens=20,
                cache_subtasks=False,
            )
            # Simulate crash while t2 was in_progress!
            dispatch_next(state_dir, "run_res", task_id="t2")
            called: list[str] = []

            def resume_llm(prompt: str, system: str, json_mode: bool, max_tokens: int):
                if "TOA Verifier" in system:
                    return (json.dumps({"verdict": "PASS", "score": 1.0, "failed_checks": [], "patch_directives": []}), 10, 5, "mock")
                if "TOA Decider" in system:
                    return ("RESUMED_FINAL", 15, 5, "mock")
                called.append(prompt)
                return ("T2_OK", 15, 5, "mock")

            r_res = resume_run(state_dir, "run_res", provider_fn=resume_llm)
            self.assertEqual(r_res["status"], "completed")
            self.assertEqual(r_res["skipped_verified"], ["t1"])
            self.assertEqual(r_res["reset_tasks"], ["t2"])
            # ONLY t2 ran — t1 was NOT re-run, AND t2 received t1's verified data!
            self.assertEqual(len(called), 1)
            self.assertIn("VERIFIED_T1_DATA", called[0])


if __name__ == "__main__":
    unittest.main()
