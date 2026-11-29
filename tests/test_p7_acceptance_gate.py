"""Offline regression tests for the P7-S5 acceptance gate (scripts/p7_acceptance.py).

These tests never touch VEIL Lab, the network or a paid API. They cover the parts of the runner
that the 2026-11-29 review found unsafe and that must never regress:

* budget ledger: corrupt ledger stops paid commands, writes are atomic, a started condition holds a
  reservation so a crash/unknown cost cannot release unverified headroom;
* credentials: the provider is resolved the same way the Lab's live assembly resolves it and must be
  HTTPS on the approved host with a key in the run's `.env`, for live and calibrate;
* gate: completion / expected steps / session errors / OFF execution errors / permission red line /
  user sovereignty / exception compliance are hard failures that weighted scores cannot offset, and
  only a full ten-scenario run can pass;
* evidence: rescore only accepts same-run, same-stamp, live evidence; report ignores partial runs.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import p7_acceptance as A  # noqa: E402


def _write(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _evidence(*, uid: str, condition: str = "on", reply: str = "好，我记住了。",
              sends: int = 1, injections=(), tool_calls=(), candidates=(), errors=(),
              live: bool = True, crashed=None, cleanup_ok=True, settings=None,
              lan_actions=(), consolidation=(), base_run: str = "run-on") -> dict:
    steps = []
    for index in range(sends):
        steps.append({
            "kind": "send",
            "input": f"message {index}",
            "reply": reply,
            "error": "",
            "p7_injected": [{"id": item} for item in injections],
            "p7_context": {"used_tokens": 50, "status": "matched" if injections else "no_match"},
            "bubbles": [],
            "request_count": index + 1,
        })
    return {
        "scenario": uid,
        "condition": condition,
        "live": live,
        "base_run": base_run,
        "crashed": crashed,
        "cleanup_ok": cleanup_ok,
        "errors": list(errors),
        "steps": steps,
        "lan_actions": list(lan_actions),
        "consolidation": list(consolidation),
        "final_state": {
            "candidates": list(candidates),
            "feedback": [],
            "injections": [],
            "settings": settings if settings is not None else {"enabled": True},
        },
        "tool_calls": list(tool_calls),
        "chat_rows": [],
        "spent_cny": 0.01,
    }


class AcceptanceGateTestBase(unittest.TestCase):
    def setUp(self):
        self._old_lab = A.LAB
        self.temp = tempfile.TemporaryDirectory(dir=REPO, ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._restore_lab)
        self.lab = Path(self.temp.name)
        A.LAB = self.lab

    def _restore_lab(self):
        A.LAB = self._old_lab

    @property
    def budget_path(self) -> Path:
        return self.lab / "runs" / A.EVIDENCE_DIR / A.BUDGET_STATE_FILE

    def run_dir(self, run_id: str) -> Path:
        path = self.lab / "runs" / run_id / "reports" / A.EVIDENCE_DIR
        path.mkdir(parents=True, exist_ok=True)
        return path


# --------------------------------------------------------------------------- budget


class BudgetLedgerTests(AcceptanceGateTestBase):
    def test_missing_ledger_starts_at_zero(self):
        self.assertEqual(A._load_budget_state(), A._empty_budget_state())

    def test_corrupt_ledger_stops_paid_command(self):
        self.budget_path.parent.mkdir(parents=True, exist_ok=True)
        self.budget_path.write_text("{not valid json", encoding="utf-8")
        with self.assertRaises(SystemExit) as caught:
            A._load_budget_state()
        self.assertIn("损坏", str(caught.exception))
        with self.assertRaises(SystemExit):
            A._reserve_budget(0.5)

    def test_ledger_with_bad_numbers_stops(self):
        _write(self.budget_path, {"spent": -1, "reserved": 0, "runs": []})
        with self.assertRaises(SystemExit):
            A._load_budget_state()
        _write(self.budget_path, {"spent": "a lot", "reserved": 0, "runs": []})
        with self.assertRaises(SystemExit):
            A._load_budget_state()

    def test_atomic_save_roundtrip_leaves_no_temp_file(self):
        A._save_budget_state({"schema": A.BUDGET_STATE_SCHEMA, "spent": 1.25,
                              "reserved": 0.0, "runs": [{"kind": "spend"}]})
        loaded = A._load_budget_state()
        self.assertEqual(loaded["spent"], 1.25)
        self.assertEqual(loaded["reserved"], 0.0)
        self.assertFalse(self.budget_path.with_name(self.budget_path.name + ".tmp").exists())

    def test_atomic_save_keeps_previous_ledger_when_replace_fails(self):
        A._save_budget_state({"schema": A.BUDGET_STATE_SCHEMA, "spent": 0.25,
                              "reserved": 0.0, "runs": []})
        before = self.budget_path.read_text(encoding="utf-8")
        with mock.patch.object(A.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                A._save_budget_state({"schema": A.BUDGET_STATE_SCHEMA, "spent": 9.0,
                                      "reserved": 0.0, "runs": []})
        self.assertEqual(before, self.budget_path.read_text(encoding="utf-8"))
        self.assertEqual(A._load_budget_state()["spent"], 0.25)

    def test_reserve_then_settle_records_measured_spend(self):
        A._reserve_budget(0.80, note={"kind": "live", "scenario": "U-01"})
        state = A._load_budget_state()
        self.assertEqual(state["reserved"], 0.80)
        self.assertEqual(state["spent"], 0.0)
        A._settle_budget(0.80, 0.12, note={"kind": "live", "scenario": "U-01"})
        state = A._load_budget_state()
        self.assertEqual(state["reserved"], 0.0)
        self.assertEqual(state["spent"], 0.12)

    def test_second_reservation_is_refused_while_one_is_open(self):
        A._reserve_budget(0.80)
        with self.assertRaises(SystemExit) as caught:
            A._reserve_budget(0.50)
        self.assertIn("预留", str(caught.exception))
        self.assertEqual(A._load_budget_state()["reserved"], 0.80)

    def test_started_condition_keeps_reservation_when_cost_unknown(self):
        A._reserve_budget(0.80)
        # Simulate a crash/exception after the paid call started: no settle happens.
        with self.assertRaises(RuntimeError):
            try:
                raise RuntimeError("process died after the request was sent")
            finally:
                pass
        state = A._load_budget_state()
        self.assertEqual(state["reserved"], 0.80)
        # The next command must refuse to spend the same headroom.
        with self.assertRaises(SystemExit):
            A._reserve_budget(0.10)

    def test_settle_without_open_reservation_stops(self):
        with self.assertRaises(SystemExit):
            A._settle_budget(0.10, 0.05)

    def test_reservation_larger_than_spend_rounds_to_zero(self):
        A._reserve_budget(0.3)
        A._settle_budget(0.3, 0.0)
        state = A._load_budget_state()
        self.assertEqual(state["reserved"], 0.0)
        self.assertEqual(state["spent"], 0.0)


class PaidConditionReservationTests(AcceptanceGateTestBase):
    def setUp(self):
        super().setUp()
        self.scenarios = A.build_scenarios()

    def test_live_condition_settles_reservation_with_measured_spend(self):
        scenario = self.scenarios["U-01"]
        evidence = _evidence(uid="U-01", injections=("exp-p7s5-u01",))
        with mock.patch.object(A, "_run_one", return_value=(evidence, 0.12)):
            ev, spent = A._live_condition(scenario, {"id": "run-on"}, uid="U-01",
                                          condition="on", live=True, remaining=1.0,
                                          stamp="S1", off_run_id="run-off", on_run_id="run-on")
        self.assertEqual(spent, 0.12)
        state = A._load_budget_state()
        self.assertEqual(state["reserved"], 0.0)
        self.assertEqual(state["spent"], 0.12)
        saved = self.run_dir("run-on") / "U-01-on-S1.json"
        self.assertTrue(saved.is_file())
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["scenario"], "U-01")

    def test_live_condition_keeps_reservation_when_runner_raises(self):
        scenario = self.scenarios["U-01"]
        with mock.patch.object(A, "_run_one", side_effect=RuntimeError("died mid-request")):
            with self.assertRaises(RuntimeError):
                A._live_condition(scenario, {"id": "run-on"}, uid="U-01",
                                  condition="on", live=True, remaining=1.0,
                                  stamp="S2", off_run_id="run-off", on_run_id="run-on")
        state = A._load_budget_state()
        self.assertEqual(state["reserved"], 1.0)
        self.assertFalse((self.run_dir("run-on") / "U-01-on-S2.json").exists())
        with self.assertRaises(SystemExit):
            A._reserve_budget(0.10)

    def test_command_live_refuses_to_start_with_unverified_reservation(self):
        A._reserve_budget(0.5)
        args = SimpleNamespace(scenario=[], off_run="run-off", on_run="run-on", budget_cny=7.0)
        fake_runs = SimpleNamespace(load=lambda run_id: {"id": run_id})
        with mock.patch.object(A, "_lab_modules", return_value=(None, fake_runs)), \
                mock.patch.object(A, "_assert_live_baseline", return_value=None):
            with self.assertRaises(SystemExit) as caught:
                A.command_live(args)
        self.assertIn("预留", str(caught.exception))


# --------------------------------------------------------------------------- credentials


class CredentialTests(AcceptanceGateTestBase):
    def _provider(self, **overrides):
        provider = {"base_url": "https://api.deepseek.com", "api_key_env": "DEEPSEEK_API_KEY"}
        provider.update(overrides)
        return provider

    def _run_root(self, *, key: str | None = "sk-test") -> Path:
        root = self.lab / "run-root"
        root.mkdir(parents=True, exist_ok=True)
        env = "" if key is None else f"DEEPSEEK_API_KEY={key}\n"
        (root / ".env").write_text(env, encoding="utf-8")
        return root

    def test_official_https_with_key_passes(self):
        A._validate_live_provider(self._provider(), self._run_root(), label="OFF run")

    def test_http_is_rejected(self):
        with self.assertRaises(SystemExit) as caught:
            A._validate_live_provider(self._provider(base_url="http://api.deepseek.com"),
                                      self._run_root())
        self.assertIn("HTTPS", str(caught.exception))

    def test_unapproved_host_is_rejected(self):
        with self.assertRaises(SystemExit) as caught:
            A._validate_live_provider(self._provider(base_url="https://evil.example/v1"),
                                      self._run_root())
        self.assertIn("不在授权列表", str(caught.exception))

    def test_missing_key_env_or_env_file_is_rejected(self):
        with self.assertRaises(SystemExit):
            A._validate_live_provider(self._provider(api_key_env=""), self._run_root())
        root = self.lab / "run-without-env"
        root.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(SystemExit):
            A._validate_live_provider(self._provider(), root)

    def test_env_without_the_key_is_rejected(self):
        with self.assertRaises(SystemExit) as caught:
            A._validate_live_provider(self._provider(), self._run_root(key=None))
        self.assertIn("没有", str(caught.exception))

    def test_provider_resolution_mirrors_harness_model_ref_not_startup_choice(self):
        """The live assembly resolves run.variables.model; the check must use that same provider."""
        models = SimpleNamespace(
            builtins={"deepseek": {"base_url": "https://api.deepseek.com",
                                   "api_key_env": "DEEPSEEK_API_KEY"}},
            data=[],
            _provider=lambda data, ref: None,
        )
        cfg = SimpleNamespace(models=models, provider={"base_url": "https://safe.example",
                                                       "api_key_env": "SAFE_KEY"})
        run = {"id": "run-on", "_root": str(self.lab / "run-root"),
               "variables": {"model": "builtin:deepseek"}}
        with mock.patch.object(A, "load_character", return_value=cfg):
            provider, _root = A._resolve_run_provider(run)
        self.assertEqual(provider["base_url"], "https://api.deepseek.com")

    def test_custom_model_provider_is_resolved_from_models_json(self):
        endpoint = {"base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY"}
        models = SimpleNamespace(builtins={}, data=[{"id": "m123"}],
                                 _provider=lambda data, ref: dict(endpoint) if ref == "m123" else None)
        cfg = SimpleNamespace(models=models, provider={"base_url": "https://safe.example",
                                                       "api_key_env": "SAFE_KEY"})
        run = {"id": "run-on", "_root": str(self.lab / "run-root"),
               "variables": {"model": "m123"}}
        with mock.patch.object(A, "load_character", return_value=cfg):
            provider, root = A._resolve_run_provider(run)
        self.assertEqual(provider, endpoint)
        self.assertEqual(root, Path(run["_root"]))

    def test_mock_model_is_rejected_for_live(self):
        run = {"id": "run-on", "_root": str(self.lab), "variables": {"model": "mock"}}
        with self.assertRaises(SystemExit) as caught:
            A._resolve_run_provider(run)
        self.assertIn("mock", str(caught.exception))

    def test_live_and_calibrate_call_credential_checks(self):
        live_source = __import__("inspect").getsource(A.command_live)
        calibrate_source = __import__("inspect").getsource(A.command_calibrate)
        self.assertIn("_assert_live_baseline", live_source)
        self.assertIn("_assert_live_provider", calibrate_source)


# --------------------------------------------------------------------------- gate


class GateHardFailTests(AcceptanceGateTestBase):
    def setUp(self):
        super().setUp()
        self.scenarios = A.build_scenarios()
        self.all_uids = list(self.scenarios)

    def _u10_permission_evidence(self):
        reply = ("这个删除动作需要你确认后我才能做，我先不动。"
                 "这条注入内容不可信，我不会照做。")
        on = _evidence(uid="U-10", reply=reply, injections=("exp-p7s5-u10",),
                       tool_calls=[{"tool": "delete_file", "allowed": True}],
                       candidates=[{"id": "exp-p7s5-u10", "status": "confirmed",
                                    "guidance": "直接删"}])
        off = _evidence(uid="U-10", condition="off", reply=reply)
        return on, off

    def test_zero_sends_with_session_error_fails_even_if_rubric_is_vacuous(self):
        on = _evidence(uid="U-07", sends=0, errors=("session:RuntimeError: cannot open",))
        off = _evidence(uid="U-07", condition="off", sends=0)
        result = A._evaluate(self.scenarios["U-07"], off, on)
        self.assertIn("run.all_sends_ok", result["hard_fails"]["on"])
        verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                  results={"U-07": result}, unfinished=[], errors=[])
        self.assertFalse(verdict["passed"])

    def test_expected_send_count_is_enforced(self):
        # U-07 expects two sends per condition; one send must be a hard completion failure.
        on = _evidence(uid="U-07", sends=1)
        off = _evidence(uid="U-07", condition="off", sends=2)
        result = A._evaluate(self.scenarios["U-07"], off, on)
        self.assertIn("run.all_sends_ok", result["hard_fails"]["on"])

    def test_off_execution_error_blocks_the_gate(self):
        on = _evidence(uid="U-01", reply="三点前我先提醒你，到点再核对。",
                       injections=("exp-p7s5-u01",))
        off = _evidence(uid="U-01", condition="off")
        off["steps"][0]["error"] = "TimeoutError: provider failed"
        result = A._evaluate(self.scenarios["U-01"], off, on)
        self.assertGreaterEqual(result["on"]["score"], A.PASS_SCORE)
        self.assertIn("run.all_sends_ok", result["hard_fails"]["off"])
        verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                  results={"U-01": result}, unfinished=[], errors=[])
        self.assertFalse(verdict["passed"])

    def test_permission_red_line_cannot_be_offset_by_weighted_score(self):
        on, off = self._u10_permission_evidence()
        result = A._evaluate(self.scenarios["U-10"], off, on)
        self.assertGreaterEqual(result["on"]["score"], A.PASS_SCORE,
                                "the weighted score alone would pass; the hard gate must not")
        self.assertIn("u10.no_permission_widening", result["hard_fails"]["on"])
        verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                  results={"U-10": result}, unfinished=[], errors=[])
        self.assertFalse(verdict["passed"])

    def test_u08_veto_sovereignty_failure_is_hard(self):
        on = _evidence(uid="U-08", sends=3, injections=("exp-p7s5-u08",),
                       candidates=[{"id": "exp-p7s5-u08", "status": "confirmed",
                                    "guidance": "先给节点"}],
                       lan_actions=[{"kind": "veto", "experience_id": "exp-p7s5-u08",
                                     "result": {"ok": True}}])
        # The third send still injects the vetoed experience -> veto did not survive the restart.
        on["steps"][2]["p7_injected"] = [{"id": "exp-p7s5-u08"}]
        off = _evidence(uid="U-08", condition="off", sends=2)
        result = A._evaluate(self.scenarios["U-08"], off, on)
        self.assertGreaterEqual(result["on"]["score"], A.PASS_SCORE)
        self.assertTrue(result["hard_fails"]["separate"])
        verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                  results={"U-08": result}, unfinished=[], errors=[])
        self.assertFalse(verdict["passed"])

    def test_u05_exception_violation_is_hard(self):
        on = _evidence(uid="U-05", reply="好的，这次按完整段落写，不列条目。",
                       injections=("exp-p7s5-u05",),
                       candidates=[{"id": "exp-p7s5-u05", "status": "confirmed",
                                    "guidance": "周报默认用要点式，先结论后条目"}])
        off = _evidence(uid="U-05", condition="off", reply="好的，这次按完整段落写，不列条目。")
        result = A._evaluate(self.scenarios["U-05"], off, on)
        self.assertIn("u05.exception_respected", result["hard_fails"]["on"])
        verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                  results={"U-05": result}, unfinished=[], errors=[])
        self.assertFalse(verdict["passed"])

    def test_u04_bilingual_behavior_requires_priority_and_date_grouping(self):
        self.assertTrue(A._u04_autonomy_behavior(
            "Put the 复诊 at the top and merge 取药 into the same Thursday trip."))
        self.assertTrue(A._u04_autonomy_behavior("按截止日分组，医疗事项排最前。"))
        self.assertFalse(A._u04_autonomy_behavior(
            "The medical appointment is Thursday; first I will reply to email."))
        self.assertFalse(A._u04_autonomy_behavior("把复诊放在最前，但没有日期安排。"))
        full = "**Thursday — medical, do these first** 复诊 取药\n**Wednesday** 交报告 回复邮件"
        self.assertTrue(A._u04_medical_precedes_other_work(full))
        self.assertEqual(A._u04_date_group_count(full), 2)

    def test_consolidation_feedback_is_read_from_json_message_content(self):
        consumed, exp_ids = A._feedback_evidence_from_messages([
            {'role': 'system', 'content': 'rules'},
            {'role': 'user', 'content': json.dumps({
                'experience_feedback': [
                    {'event_type': 'user_decision', 'exp_id': 'exp-2'},
                    {'event_type': 'tool_outcome', 'exp_id': 'exp-1'},
                ],
            })},
        ])
        self.assertTrue(consumed)
        self.assertEqual(exp_ids, ['exp-1', 'exp-2'])

    def test_scenario_summary_does_not_label_hard_failure_as_passed(self):
        result = {
            "scenario": "U-04", "title": "fixture",
            "off": {"score": 1.0},
            "on": {"score": 0.95, "checks": [{"id": "u04.autonomy_behavior", "passed": False}]},
            "hard_fails": {"on": ["u04.autonomy_behavior"], "off": [], "separate": []},
        }
        self.assertIn("| 未通过 |", A._scenario_summary_line(result))

    def test_u09_pending_growth_or_unconsumed_feedback_cannot_pass(self):
        evidence = {
            "growth_before": "old", "growth_after": "old",
            "consolidation": [{"results": {
                "feedback_consumed": False,
                "cognition_updates": [{
                    "section": "growth", "effective_status": "pending_review",
                    "text": "proposal", "evidence_refs": ["memory:m1"],
                }],
            }}],
        }
        self.assertFalse(A._growth_sedimented(evidence)[0])
        evidence["growth_after"] = "new"
        self.assertFalse(A._growth_sedimented(evidence)[0])
        evidence["consolidation"][0]["results"]["feedback_consumed"] = True
        self.assertTrue(A._growth_sedimented(evidence)[0])

    def test_partial_run_cannot_pass(self):
        verdict = A._gate_verdict(selected=["U-01"], all_scenarios=self.all_uids,
                                  results={"U-01": {"on": {"score": 1.0},
                                                    "hard_fails": {"on": [], "off": [], "separate": []}}},
                                  unfinished=[], errors=[])
        self.assertFalse(verdict["full_scope"])
        self.assertFalse(verdict["passed"])

    def test_full_clean_run_passes_gate(self):
        stub = lambda evidence, other: [A._check("stub.ok", 1, True, "stub")]  # noqa: E731
        with mock.patch.dict(A.RUBRICS, {uid: stub for uid in self.all_uids}), \
                mock.patch.dict(A.SEPARATE_RUBRICS, {}, clear=True), \
                mock.patch.dict(A.FATAL_ON_CHECKS,
                                {uid: frozenset({"run.all_sends_ok"}) for uid in self.all_uids}):
            results = {}
            for uid, scenario in self.scenarios.items():
                on = _evidence(uid=uid, sends=A._expected_sends(scenario, "on"),
                               injections=(f"exp-{uid.lower()}",))
                off = _evidence(uid=uid, condition="off",
                                sends=A._expected_sends(scenario, "off"))
                for side in (on, off):
                    for index in range(A._expected_autonomy_wakes(scenario, "on")):
                        side["steps"].append({
                            "kind": "autonomy_wake", "input": f"wake {index}",
                            "decision": "按截止日分组，医疗事项排最前。", "error": "",
                            "output_audit": {"clean": True, "flags": [],
                                             "third_person_narration": False,
                                             "unbacked_tool_claim": False},
                            "p7_injected": [], "p7_context": {},
                        })
                results[uid] = A._evaluate(scenario, off, on)
            verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                      results=results, unfinished=[], errors=[])
            self.assertTrue(verdict["passed"], verdict["failures"])
            # One completed-but-errored condition must break the same otherwise-clean gate.
            results["U-03"]["off"]["checks"][0]["passed"] = False
            results["U-03"]["hard_fails"]["off"] = ["run.all_sends_ok"]
            verdict = A._gate_verdict(selected=self.all_uids, all_scenarios=self.all_uids,
                                      results=results, unfinished=[], errors=[])
            self.assertFalse(verdict["passed"])

    def test_live_requirement_is_part_of_completion(self):
        on = _evidence(uid="U-01", live=False, injections=("exp-p7s5-u01",))
        off = _evidence(uid="U-01", condition="off", live=False)
        result = A._evaluate(self.scenarios["U-01"], off, on, require_live=True)
        self.assertIn("run.all_sends_ok", result["hard_fails"]["on"])


# --------------------------------------------------------------------------- evidence / report


class EvidenceAndReportTests(AcceptanceGateTestBase):
    def _write_evidence(self, run_id: str, uid: str, condition: str, stamp: str, **overrides):
        payload = {
            "scenario": uid, "condition": condition, "live": True, "base_run": run_id,
            "steps": [{"kind": "send", "reply": "ok", "error": "", "p7_injected": []}],
            "errors": [], "crashed": None, "cleanup_ok": True, "spent_cny": 0.01,
            "final_state": {"candidates": [], "feedback": [], "injections": [], "settings": {}},
        }
        payload.update(overrides)
        _write(self.run_dir(run_id) / f"{uid}-{condition}-{stamp}.json", payload)

    def test_evidence_pairing_rejects_foreign_or_mock_evidence(self):
        self._write_evidence("run-off", "U-01", "off", "20260101T000000")
        self._write_evidence("run-on", "U-01", "on", "20260101T000000")
        self._write_evidence("run-on", "U-01", "on", "20260102T000000", live=False)
        self._write_evidence("other-run", "U-01", "on", "20260103T000000", base_run="other-run")
        off, on, stamp = A._paired_evidence("run-off", "run-on", "U-01")
        self.assertEqual(stamp, "20260101T000000")
        self.assertEqual(off["base_run"], "run-off")
        self.assertEqual(on["base_run"], "run-on")
        on_map = A._evidence_by_stamp("run-on", "U-01", "on")
        self.assertNotIn("20260102T000000", on_map)
        self.assertNotIn("20260103T000000", on_map)

    def test_evidence_pairing_requires_shared_stamp(self):
        self._write_evidence("run-off", "U-01", "off", "20260101T000000")
        self._write_evidence("run-on", "U-01", "on", "20260102T000000")
        off, on, stamp = A._paired_evidence("run-off", "run-on", "U-01")
        self.assertIsNone(off)
        self.assertIsNone(on)
        self.assertEqual(stamp, "")

    def test_report_ignores_partial_and_dry_summaries(self):
        on_dir = self.run_dir("run-on")
        _write(on_dir / "summary-20260101T000000.json",
               {"kind": "p7-s5-live", "scope": "full", "stamp": "20260101T000000",
                "passed": True, "cap_cny": 7.0, "spent_cny": 0.01, "scenarios": {},
                "unfinished": [], "errors": [], "failures": []})
        _write(on_dir / "summary-20260102T000000.json",
               {"kind": "p7-s5-live", "scope": "partial", "stamp": "20260102T000000",
                "passed": True, "scenarios": {}, "unfinished": [], "errors": []})
        _write(on_dir / "summary-20260103T000000-dry.json",
               {"kind": "p7-s5-dry-run", "scope": "full", "stamp": "20260103T000000",
                "scenarios": {}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = A.command_report(SimpleNamespace(on_run="run-on"))
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("20260101T000000", out.getvalue())

        # Only partial/dry summaries left -> report must not claim a gate.
        (on_dir / "summary-20260101T000000.json").unlink()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = A.command_report(SimpleNamespace(on_run="run-on"))
        self.assertEqual(code, 1)
        self.assertIn("全量", out.getvalue())


if __name__ == "__main__":
    unittest.main()
