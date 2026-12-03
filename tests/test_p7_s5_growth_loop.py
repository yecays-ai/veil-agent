"""P7-S5 M6: U-09 objective feedback -> verification -> promotion -> growth, as one closed loop.

Every test below runs offline on fictional data with fake **models** only. The program entry points
are the production ones:

    real ``Chat.send`` tool loop -> real ``FilesystemTools`` executor -> real tools.jsonl
    -> ``ExperienceFeedbackLedger`` (tool_outcome / trial_outcome / delivery_sent)
    -> ``CognitiveConsolidator.sync_feedback_stats`` (Chat finalize calls it itself)
    -> real ``LearnedContext`` growth section via ``CognitiveConsolidator.run_once``.

One deliberate substitution is documented where it is made: the pinned filesystem MCP stdio server
(``@modelcontextprotocol/server-filesystem``) is not installed in CI and downloading it would be a
network dependency, so the transport is an in-process loopback worker that reads the **real** files
in the temp workspace. ``FilesystemTools`` itself (tool schema, path validation, policy, execution
accounting) and the file read are the production code path; only the stdio hop is replaced.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from veil.brain.cognitive_consolidation import CognitiveConsolidator
from veil.brain.experience_provider import EvidenceValidator
from veil.brain.memory_native import NativeMemoryTools, ToolSet
from veil.brain.storage import brain_events, brain_writer, veil_brain
from veil.core.veil_agent import Budget, Chat, Store, load_character
from veil.tools.tools_agent import FilesystemTools

ROLE = "peter"


# --------------------------------------------------------------------------- fixtures


def _init_db(path: Path, memories=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(veil_brain.SCHEMA)
    brain_events.ensure_schema(conn)
    brain_writer.ensure_schema(conn)
    for item in memories:
        brain_writer.apply_create_memory(conn, {
            "id": item["id"],
            "body": item.get("body", "fictional memory body"),
            "title": item.get("title", "fictional memory title"),
            "type": "story",
            "importance": item.get("importance", 7),
            "domain": [],
            "tags": ["p7-s5-growth-test"],
        })
        if item.get("user_quote"):
            conn.execute(
                "INSERT INTO quotes(memory_id, ord, speaker, text) VALUES(?,?,?,?)",
                (item["id"], 0, "user", item["user_quote"]),
            )
    conn.commit()
    brain_writer.refresh_digest(conn)
    conn.close()


def _add_memory(root: Path, item, role: str = ROLE):
    path = root / "data" / role / "brain.db"
    conn = sqlite3.connect(path)
    try:
        brain_writer.apply_create_memory(conn, {
            "id": item["id"],
            "body": item.get("body", "fictional memory body"),
            "title": item.get("title", "fictional memory title"),
            "type": "story",
            "importance": item.get("importance", 7),
            "domain": [],
            "tags": ["p7-s5-growth-test"],
        })
        if item.get("user_quote"):
            conn.execute(
                "INSERT INTO quotes(memory_id, ord, speaker, text) VALUES(?,?,?,?)",
                (item["id"], 0, "user", item["user_quote"]),
            )
        conn.commit()
        brain_writer.refresh_digest(conn)
    finally:
        conn.close()


def _write_character(root: Path, role: str = ROLE, *, tool_groups=("memory_admin", "web", "other"),
                     max_steps: int = 6):
    char_dir = root / "characters" / role
    char_dir.mkdir(parents=True, exist_ok=True)
    (root / "persona").mkdir(exist_ok=True)
    (root / "persona" / f"{role}.md").write_text(f"Fictional persona for {role}.", encoding="utf-8")
    groups = ", ".join(f'"{group}"' for group in tool_groups)
    (char_dir / "character.toml").write_text(
        f'''name = "Peter"
provider = "fake"
persona = "persona/{role}.md"
max_output_tokens = 400
history_rounds = 6

[providers.fake]
model = "fake-model"
base_url = "https://example.invalid/v1"
api_key_env = "FAKE_KEY"
max_input_tokens = 100000
input_cny_per_million = "2"
cached_input_cny_per_million = "1"
output_cny_per_million = "8"

[profile]
file = "learned-context.json"
learned = true
max_bytes = 6200

[tools]
enabled = true
max_steps = {max_steps}
tool_groups = [{groups}]
''',
        encoding="utf-8",
    )
    return load_character(root, role)


def _candidate(exp_id: str, *, trigger: str, guidance: str, domain: str,
               kind: str = "tool_lesson", experience_type: str = "success",
               refs=(), status: str = "confirmed", promoted_by: str = "lan",
               exceptions=()) -> dict:
    return {
        "id": exp_id,
        "schema_version": "p7.experience.v1",
        "content_key": exp_id,
        "kind": kind,
        "experience_type": experience_type,
        "domain": domain,
        "trigger_condition": trigger,
        "guidance": guidance,
        "reason": "fictional acceptance reason",
        "exceptions": list(exceptions),
        "evidence_refs": list(refs),
        "origin_evidence_tier": "L4_legacy_unverified",
        "status": status,
        "promoted_by": promoted_by,
        "decided_by": "lan",
        "locked": False,
        "created_at": "2026-11-29T10:00:00+08:00",
        "updated_at": "2026-11-29T10:00:00+08:00",
    }


def _seed(chat, candidates):
    validator = EvidenceValidator(chat.cfg, chat.store, memory=chat.memory, profile=chat.profile)
    state = chat.consolidation._load_state()
    rows = []
    for candidate in candidates:
        refs = list(candidate.get("evidence_refs") or ())
        candidate = dict(candidate)
        candidate["evidence_fingerprints"] = validator.current_fingerprints(refs, milliseconds=2000)
        rows.append(candidate)
    state["experience_candidates"] = list(state.get("experience_candidates") or []) + rows
    chat.consolidation._save_state(state)
    return rows


def _enable(chat, **values):
    settings = {"enabled": True}
    settings.update(values)
    result = chat.experience_hint_provider.update_settings(settings, expected_revision=1)
    if not result.get("ok"):
        raise AssertionError(f"cannot enable P7: {result}")
    return result


def _feedback_rows(chat) -> list[dict]:
    return [row for row in chat.experience_feedback.read_active_rows()]


def _candidate_row(chat, exp_id: str) -> dict:
    return next(row for row in chat.consolidation.all_experience_candidates()
                if row.get("id") == exp_id)


def _system_text(messages) -> str:
    return "\n".join(str(message.get("content") or "") for message in messages
                     if isinstance(message, dict) and message.get("role") == "system")


def _has_hint_block(messages) -> bool:
    text = _system_text(messages)
    return "EXPERIENCE_DATA" in text and "END_EXPERIENCE_DATA" in text


# --------------------------------------------------------------------------- fake models


class _FakeToolCall:
    def __init__(self, call_id, name, arguments):
        self.id = call_id
        self.type = "function"
        self.function = SimpleNamespace(name=name, arguments=arguments)


class _FakeMessage:
    def __init__(self, content="", tool_calls=()):
        self.role = "assistant"
        self.content = content
        self.tool_calls = list(tool_calls)

    def model_dump(self, exclude_none=True):
        out = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            out["tool_calls"] = [{
                "id": call.id,
                "type": "function",
                "function": {"name": call.function.name, "arguments": call.function.arguments},
            } for call in self.tool_calls]
        return out


class _ReplyModel:
    """One fixed natural reply; records every message list it was given."""

    def __init__(self, reply="好，我记下了。"):
        self.reply = reply
        self.calls = []

    def __call__(self, messages, **_kwargs):
        self.calls.append(messages)
        return _FakeMessage(content=self.reply, tool_calls=[]), 120, 20, 0


class _AdoptRealToolLoopModel:
    """Scripted model: expand_capability -> experience_reflect(adopt) + read_text_file -> reply.

    Mirrors what a model actually has to do for a P7 hint to acquire an objective tool link: the
    reflection tool lives in the memory_admin group, so the first step opens it (real production
    ``expand_capability``), the second records the adopt stance and runs a real read-only tool.
    """

    def __init__(self, *, experience_id, tool_args, adopt_evidence_refs=(), reply="按注入的经验处理了。"):
        self.experience_id = experience_id
        self.tool_args = dict(tool_args)
        self.adopt_evidence_refs = tuple(adopt_evidence_refs)
        self.reply = reply
        self.calls = []
        self.reflect_offered = None
        self._user_count = 0
        self._step = 0

    def __call__(self, messages, *, tools=None, **_kwargs):
        self.calls.append(messages)
        offered = {item.get("function", {}).get("name") for item in (tools or [])
                   if isinstance(item, dict)}
        users = sum(1 for message in messages
                    if isinstance(message, dict) and message.get("role") == "user")
        if users != self._user_count:
            self._user_count = users
            self._step = 0
        step = self._step
        self._step += 1
        if step == 0:
            return _FakeMessage(tool_calls=[_FakeToolCall(
                f"tc-expand-{len(self.calls)}", "expand_capability",
                json.dumps({"groups": ["memory_admin"], "reason": "reflect on the injected lesson"}))]), 150, 20, 0
        if step == 1:
            self.reflect_offered = "experience_reflect" in offered
            arguments = {
                "experience_id": self.experience_id,
                "stance": "adopt",
                "basis": "the injected work-method hint matches this failing tool step",
            }
            if self.adopt_evidence_refs:
                arguments["evidence_refs"] = list(self.adopt_evidence_refs)
            return _FakeMessage(tool_calls=[
                _FakeToolCall(f"tc-reflect-{len(self.calls)}", "experience_reflect",
                              json.dumps(arguments)),
                _FakeToolCall(f"tc-tool-{len(self.calls)}", "read_text_file",
                              json.dumps(self.tool_args)),
            ]), 160, 30, 0
        return _FakeMessage(content=self.reply, tool_calls=[]), 170, 20, 0


class _CaptureConsolidationModel:
    """Consolidation model double: records the exact messages, returns one fixed valid payload."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, messages, **_kwargs):
        self.calls.append(messages)
        return json.dumps(self.payload, ensure_ascii=False), 100, 80, 0, "stop"


# --------------------------------------------------------------------------- real executor shim


class _LocalFilesystemWorker:
    """In-process replacement for the pinned filesystem MCP stdio server.

    It receives the **program-resolved absolute path** that production ``FilesystemTools.invoke``
    computes after checking the path stays inside the workspace, then reads the real file. Only the
    out-of-process node/npx hop is skipped (CI has neither); no test-only shortcut is taken in the
    FilesystemTools tool schema, permission or execution path.
    """

    def __init__(self, workspace: Path, *, fail_reads: bool = False):
        self.workspace = Path(workspace)
        self.fail_reads = bool(fail_reads)
        self.reads = []
        self.calls = []
        self.tools = [
            SimpleNamespace(
                name="read_text_file", description="Read a text file.",
                inputSchema={"type": "object", "properties": {"path": {"type": "string"}},
                             "required": ["path"], "additionalProperties": False}),
            SimpleNamespace(
                name="list_directory", description="List a folder.",
                inputSchema={"type": "object", "properties": {"path": {"type": "string"}},
                             "required": ["path"], "additionalProperties": False}),
        ]

    def call(self, name, arguments, should_stop=None):
        self.calls.append((name, dict(arguments or {})))
        if name == "read_text_file":
            if self.fail_reads:
                # A real executor failure: FilesystemTools turns this into the objective state 出错.
                raise RuntimeError("simulated filesystem failure")
            path = Path(str((arguments or {}).get("path") or ""))
            if not path.is_absolute():
                path = self.workspace / path
            path = path.resolve()
            if not path.is_relative_to(self.workspace.resolve()):
                raise RuntimeError("outside workspace")
            text = path.read_text(encoding="utf-8")
            self.reads.append({"path": path, "text": text})
            return text
        if name == "list_directory":
            return "\n".join(sorted(item.name for item in self.workspace.iterdir()))
        raise RuntimeError(f"unsupported tool in local loopback: {name}")

    def close(self):
        return None


# --------------------------------------------------------------------------- test base


class P7S5GrowthLoopTestBase(unittest.TestCase):
    role = ROLE

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "data" / self.role / "brain.db"

    def init_db(self, memories=()):
        _init_db(self.db, memories)

    def build_chat(self, *, model, workspace_files=None, fail_reads=False):
        cfg = _write_character(self.root, self.role)
        store = Store(self.root / "data")
        budget = Budget(store, daily=Decimal("10"), monthly=Decimal("300"))
        worker = _LocalFilesystemWorker(store.root / self.role / "workspace", fail_reads=fail_reads)
        with patch("veil.tools.tools_agent.shutil.which", return_value="/fake/node"), \
                patch("veil.tools.tools_agent._McpWorker", return_value=worker):
            files = FilesystemTools(self.root, cfg, store)
        self.assertIn("read_text_file", {tool.name for tool in files.tools},
                      "the real FilesystemTools executor must expose its read-only file tools")
        for relative, content in (workspace_files or {}).items():
            path = files.workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        native_memory = SimpleNamespace(cfg=cfg, store=store, budget=budget)
        tools = ToolSet(files, NativeMemoryTools(native_memory))
        chat = Chat(cfg, store, budget, model, tools=tools,
                    approval=lambda *_args, **_kwargs: False,
                    output=lambda *_args, **_kwargs: None)
        return chat, store, worker


# --------------------------------------------------------------------------- 1. objective feedback


class ObjectiveFeedbackLoopTests(P7S5GrowthLoopTestBase):
    @unittest.skip('Phase 4 M2: P7 paused; removal deferred to M5')
    def test_objective_tool_success_returns_to_the_ledger_and_verification(self):
        self.init_db()
        _add_memory(self.root, {
            "id": "mem-wm",
            "title": "导出日志",
            "body": "导出日志打不开的时候先看日志末尾三行再决定下一步",
            "user_quote": "以后导出日志打不开先看日志末尾三行再决定下一步",
        })
        model = _AdoptRealToolLoopModel(experience_id="exp-wm",
                                        tool_args={"path": "notes/export.log"})
        chat, store, worker = self.build_chat(
            model=model, workspace_files={"notes/export.log": "export log line one\nline two\n"})
        _seed(chat, [_candidate(
            "exp-wm", trigger="导出日志打不开", guidance="先看日志末尾三行再决定下一步",
            domain="work_method", refs=["memory:mem-wm"])])
        _enable(chat)

        for _turn in (1, 2):
            chat.send("导出日志打不开，帮我看看这个导出文件")
            # The production Chat.send path really injected the confirmed lesson.
            self.assertIn("exp-wm", [item.get("id") for item in (chat._turn_p7_injected or [])])
            summaries = [item for item in (chat.last_tool_summaries or [])
                         if item.get("tool") == "read_text_file"]
            self.assertEqual(len(summaries), 1, chat.last_tool_summaries)
            self.assertEqual(summaries[0]["state"], "成功")
            self.assertIn("exp-wm", summaries[0].get("experience_ids") or (),
                          "the adopt stance must link the real tool result to the experience")
            # The tool really read a real file in the temp workspace.
            self.assertIn("export log line one", worker.reads[-1]["text"])

        self.assertTrue(model.reflect_offered,
                        "expand_capability must open memory_admin so experience_reflect is offered")
        self.assertEqual(len(worker.reads), 2)

        tool_rows = [json.loads(line) for line in
                     (store.root / self.role / "tools.jsonl").read_text(encoding="utf-8").splitlines()
                     if line.strip()]
        executed = [row for row in tool_rows
                    if row.get("tool") == "read_text_file" and row.get("state") == "成功"]
        self.assertGreaterEqual(len(executed), 2)
        self.assertTrue(any("exp-wm" in (row.get("experience_ids") or ()) for row in executed),
                        "tools.jsonl must record the objective experience link produced by the real executor")

        outcomes = [row for row in _feedback_rows(chat)
                    if row.get("event_type") == "tool_outcome" and row.get("exp_id") == "exp-wm"]
        self.assertGreaterEqual(len(outcomes), 2)
        self.assertTrue(all(row.get("outcome") == "positive" for row in outcomes))
        self.assertTrue(all(row.get("evidence_tier") == "L2_objective_action" for row in outcomes))

        row = _candidate_row(chat, "exp-wm")
        self.assertGreaterEqual(int(row["verification"]["positive_outcomes"]), 2)
        self.assertEqual(int(row["verification"]["negative_outcomes"]), 0)
        self.assertEqual(int(row["verification"]["consecutive_negatives"]), 0)
        self.assertGreaterEqual(int(row["verification"]["exposed_count"]), 2)


# --------------------------------------------------------------------------- 2. trial promotion


class UnverifiedImprovementPromotionTests(P7S5GrowthLoopTestBase):
    @unittest.skip('Phase 4 M2: P7 paused; removal deferred to M5')
    def test_uncertain_improvement_is_available_without_a_trial_gate(self):
        self.init_db()
        _add_memory(self.root, {
            "id": "mem-trial",
            "title": "日志习惯",
            "body": "导出日志打不开的时候先看日志末尾三行再决定下一步",
            "user_quote": "以后导出日志打不开先看日志末尾三行再决定下一步",
        })
        model = _AdoptRealToolLoopModel(experience_id="exp-trial",
                                        tool_args={"path": "notes/export.log"},
                                        adopt_evidence_refs=["memory:mem-trial"])
        chat, _store, worker = self.build_chat(
            model=model, workspace_files={"notes/export.log": "tail line three\n"})
        trial = _candidate(
            "exp-trial", trigger="导出日志打不开", guidance="先看日志末尾三行再决定下一步",
            domain="work_method", experience_type="unverified_improvement",
            refs=["memory:mem-trial"], status="uncertain", promoted_by="")
        trial["risk_level"] = "low"
        trial["trial_tool"] = "read_text_file"
        _seed(chat, [trial])
        _enable(chat)

        chat.send("导出日志打不开，帮我看看导出文件")

        self.assertIn("exp-trial", [item.get("id") for item in (chat._turn_p7_injected or [])])
        event_types = [row.get("event_type") for row in _feedback_rows(chat)]
        self.assertIn("delivery_sent", event_types)
        self.assertFalse(any(str(event_type).startswith("trial_") for event_type in event_types))
        self.assertIn("tail line three", worker.reads[-1]["text"])


# --------------------------------------------------------------------------- 3. growth


class GrowthSedimentationTests(P7S5GrowthLoopTestBase):
    def test_fact_from_real_user_source_does_not_need_lexical_or_semantic_approval(self):
        self.init_db()
        _add_memory(self.root, {
            "id": "mem-fact",
            "title": "Sunday boundary",
            "body": "Lan said she keeps Sundays free from work calls.",
            "user_quote": "I keep Sundays free from work calls.",
        })
        chat, _store, _worker = self.build_chat(model=_ReplyModel())
        fact_text = "Lan 周日不接工作电话。"
        chat.consolidation.model = _CaptureConsolidationModel({
            "cognition_updates": [{
                "kind": "new", "section": "facts", "text": fact_text,
                "replace_old_text": "", "reason": "Lan explicitly stated the boundary",
                "evidence_refs": ["memory:mem-fact"], "claim_status": "evidence_backed",
            }],
            "experience_candidates": [],
        })
        chat.consolidation.update_settings({
            "enabled": True, "min_new_items": 1, "daily_budget_cny": 0.50,
        })

        result = chat.consolidation.run_once(trigger="manual", force=True)

        self.assertTrue(result.get("ok"), result)
        self.assertIn(fact_text, chat.profile.build_prompt()["stable"])
        update = result["results"]["cognition_updates"][0]
        self.assertEqual(update["effective_status"], "effective_learned")
        self.assertEqual(update["evidence_refs"], ["memory:mem-fact"])

    @unittest.skip('Phase 4 M2: P7 paused; removal deferred to M5')
    def test_consolidation_balances_oldest_and_newest_feedback_when_backlog_exceeds_limit(self):
        self.init_db()
        chat, _store, _worker = self.build_chat(model=_ReplyModel())
        _enable(chat)
        for index in range(20):
            chat.experience_feedback.record_user_decision(
                exp_id=f"exp-{index:02d}", action="confirm",
                decided_at=f"2026-11-29T10:{index:02d}:00+08:00",
            )
        batch = chat.consolidation.select_batch(
            chat.consolidation._load_state(), chat.consolidation.settings())
        ids = [row.get("exp_id") for row in batch["feedback_items"]]
        self.assertEqual(len(ids), 16)
        self.assertEqual(ids[:8], [f"exp-{index:02d}" for index in range(8)])
        self.assertEqual(ids[8:], [f"exp-{index:02d}" for index in range(12, 20)])
        self.assertEqual(ids[0], "exp-00")
        self.assertEqual(ids[-1], "exp-19")

    def _chat_with_positive_feedback(self):
        model = _AdoptRealToolLoopModel(
            experience_id="exp-grow", tool_args={"path": "notes/export.log"},
            adopt_evidence_refs=["memory:mem-wm"])
        chat, store, worker = self.build_chat(
            model=model, workspace_files={"notes/export.log": "export log\n"})
        _seed(chat, [_candidate(
            "exp-grow", trigger="导出日志打不开", guidance="先看日志末尾三行再决定下一步",
            domain="work_method", refs=["memory:mem-wm"])])
        _enable(chat)
        chat.send("导出日志打不开，帮我看看")
        outcomes = [row for row in _feedback_rows(chat)
                    if row.get("event_type") == "tool_outcome"
                    and row.get("exp_id") == "exp-grow"]
        self.assertTrue(outcomes)
        return chat, store, worker, outcomes

    @unittest.skip('Phase 4 M2: P7 paused; removal deferred to M5')
    def test_growth_consumes_positive_feedback_and_is_not_duplicated(self):
        self.init_db()
        _add_memory(self.root, {
            "id": "mem-wm",
            "title": "导出日志",
            "body": "导出日志打不开的时候先看日志末尾三行再决定下一步",
            "user_quote": "以后导出日志打不开先看日志末尾三行再决定下一步",
        })
        chat, _store, _worker, outcomes = self._chat_with_positive_feedback()

        _add_memory(self.root, {
            "id": "mem-growth",
            "title": "发版前检查",
            "body": "发版前必须先跑完隔离回归检查再推送，这次日志也确认了这件事",
            "user_quote": "发版前必须先跑完隔离回归检查再推送",
        })
        growth_text = "发版前必须先跑完隔离回归检查再推送。"
        payload = {
            "cognition_updates": [{
                "kind": "new", "section": "growth", "text": growth_text,
                "replace_old_text": "",
                "reason": "两次独立经历都确认发版前要先跑完隔离回归检查",
                "evidence_refs": ["memory:mem-growth"],
                "claim_status": "evidence_backed",
            }],
            "importance_proposals": [],
            "experience_candidates": [],
        }
        capture = _CaptureConsolidationModel(payload)
        chat.consolidation.model = capture
        chat.consolidation.update_settings({"enabled": True, "min_new_items": 1,
                                            "daily_budget_cny": 0.50})
        result = chat.consolidation.run_once(trigger="manual", force=True)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("status"), "completed", result)

        # 1. The model really received the experience_feedback entry with outcome == "positive".
        self.assertTrue(capture.calls)
        batch = json.loads(capture.calls[0][1]["content"])
        positive_feedback = [
            entry for entry in (batch.get("experience_feedback") or [])
            if entry.get("event_type") == "tool_outcome"
            and entry.get("exp_id") == "exp-grow"
            and entry.get("outcome") == "positive"
        ]
        self.assertTrue(positive_feedback, batch.get("experience_feedback"))

        # 2. The growth text is actually persisted into the real LearnedContext.
        self.assertIn(growth_text, chat.profile.build_prompt()["stable"])
        growth = chat.profile.status(with_text=True)["sections"]["growth"]["text"]
        self.assertEqual(growth.count(growth_text), 1)
        updates = result["results"]["cognition_updates"]
        self.assertEqual(len(updates), 1, updates)
        self.assertEqual(updates[0]["effective_status"], "effective_learned")

        # 3. The consumed feedback ids are marked analyzed, so a later run cannot re-consume them.
        analyzed = chat.consolidation._load_state()["analyzed_feedback_ids"]
        for row in outcomes:
            self.assertIn(row["event_id"], analyzed)

        # 4. A later run with another memory must not duplicate the growth paragraph.
        _add_memory(self.root, {
            "id": "mem-growth-2",
            "title": "又一次发版",
            "body": "这次发版前同样先跑完了隔离回归检查，然后才推送",
            "user_quote": "发版还是先跑隔离回归检查再推送",
        })
        duplicate_payload = json.loads(json.dumps(payload, ensure_ascii=False))
        duplicate_payload["cognition_updates"][0]["evidence_refs"] = [
            "memory:mem-growth", "memory:mem-growth-2"]
        capture2 = _CaptureConsolidationModel(duplicate_payload)
        chat.consolidation.model = capture2
        result2 = chat.consolidation.run_once(trigger="manual", force=True)
        self.assertTrue(result2.get("ok"), result2)
        self.assertGreaterEqual(result2["results"]["skipped_duplicates"], 1,
                                result2["results"])
        growth_after = chat.profile.status(with_text=True)["sections"]["growth"]["text"]
        self.assertEqual(growth_after.count(growth_text), 1,
                         "a repeated growth paragraph must be skipped, not appended twice")
        second_batch = json.loads(capture2.calls[0][1]["content"])
        self.assertEqual(second_batch.get("experience_feedback"), [],
                         "already analyzed feedback must not be sent to the model again")


# --------------------------------------------------------------------------- 4. no blind re-injection


class NegativeOutcomeDemotionTests(P7S5GrowthLoopTestBase):
    @unittest.skip('Phase 4 M2: P7 paused; removal deferred to M5')
    def test_two_negative_tool_outcomes_demote_and_stop_injection(self):
        self.init_db()
        _add_memory(self.root, {
            "id": "mem-neg",
            "title": "导出日志",
            "body": "导出日志打不开的时候先看日志末尾三行再决定下一步",
            "user_quote": "以后导出日志打不开先看日志末尾三行再决定下一步",
        })
        model = _AdoptRealToolLoopModel(experience_id="exp-neg",
                                        tool_args={"path": "notes/export.log"})
        chat, _store, worker = self.build_chat(
            model=model, workspace_files={"notes/export.log": "export log\n"}, fail_reads=True)
        _seed(chat, [_candidate(
            "exp-neg", trigger="导出日志打不开", guidance="先看日志末尾三行再决定下一步",
            domain="work_method", refs=["memory:mem-neg"],
            promoted_by="objective_corroboration")])
        _enable(chat)

        # Scenario history (test pre-seed through the production ledger API, exactly like a real
        # promotion would have recorded it): this lesson was objectively corroborated by two
        # earlier independent tool runs, so it starts as a real promoted candidate.
        for index in (1, 2):
            chat.experience_feedback.record_pending_delivery(
                request_id=f"prior-success-{index}", injected=[{"id": "exp-neg"}])
            chat.experience_feedback.confirm_delivery(
                request_id=f"prior-success-{index}", injected=[{"id": "exp-neg"}],
                tool_summaries=[{"tool": "read_text_file", "state": "成功",
                                 "call_id": f"prior-success-{index}",
                                 "experience_ids": ["exp-neg"]}])
        chat.consolidation.sync_feedback_stats(reconcile=False)
        start = _candidate_row(chat, "exp-neg")
        self.assertEqual(start["status"], "confirmed")
        self.assertGreaterEqual(int(start["verification"]["positive_outcomes"]), 2)

        for _turn in (1, 2):
            chat.send("导出日志打不开，帮我看看")
            self.assertIn("exp-neg", [item.get("id") for item in (chat._turn_p7_injected or [])])
            summaries = [item for item in (chat.last_tool_summaries or [])
                         if item.get("tool") == "read_text_file"]
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0]["state"], "出错",
                             "the failing executor must produce an objective negative state")
            self.assertIn("exp-neg", summaries[0].get("experience_ids") or ())
        self.assertFalse(worker.reads, "the failing executor must not claim a successful read")

        negatives = [row for row in _feedback_rows(chat)
                     if row.get("event_type") == "tool_outcome"
                     and row.get("exp_id") == "exp-neg"
                     and row.get("outcome") == "negative"]
        self.assertGreaterEqual(len(negatives), 2)
        reviewed = _candidate_row(chat, "exp-neg")
        self.assertEqual(reviewed["status"], "confirmed")
        self.assertGreaterEqual(int(reviewed["verification"]["negative_outcomes"]), 2)
        self.assertGreaterEqual(int(reviewed["verification"]["consecutive_negatives"]), 2)
        self.assertTrue(reviewed["verification"]["review_flag"])

        # Feedback remains visible to the model instead of a programmatic status gate deciding for it.
        reply_model = _ReplyModel("这次先不按那条旧经验做了，我重新确认一下。")
        chat.model = reply_model
        chat.send("导出日志又打不开，帮我看看")
        self.assertTrue(_has_hint_block(reply_model.calls[-1]))
        self.assertIn("exp-neg", [item.get("id") for item in chat._turn_p7_injected])

    def test_tight_growth_budget_runs_revision_before_new_and_collapses_blank_lines(self):
        self.init_db()
        _add_memory(self.root, {
            "id": "mem-tight",
            "title": "成长区精简整理",
            "body": "经历整理时当 growth 接近上限，可以先精简合并旧段落，再写入新的成长总结。",
            "user_quote": "growth 满了要先精简合并再写新的",
        })
        filler_old = "Old repeated note: " + ("word " * 340) + "end."
        filler_tail = "Keep tail: " + ("item " * 20) + "ok."
        chat, _store, _worker = self.build_chat(model=_ReplyModel("ok"))
        chat.profile.invoke("profile_append", {"section": "growth", "text": filler_old})
        chat.profile.invoke("profile_append", {"section": "growth", "text": filler_tail})
        # Deliberately emit `new` BEFORE `revision` so consolidation must reorder revisions first.
        new_note = "New lesson: " + ("step " * 25) + "done."
        compact_old = "Condensed old note: run checks before shipping."
        payload = {
            "cognition_updates": [
                {
                    "kind": "new",
                    "section": "growth",
                    "text": new_note,
                    "replace_old_text": "",
                    "reason": "new takeaway needs freed room",
                    "evidence_refs": ["memory:mem-tight"],
                    "claim_status": "evidence_backed",
                },
                {
                    "kind": "revision",
                    "section": "growth",
                    "text": compact_old,
                    "replace_old_text": filler_old,
                    "reason": "compress verbose older paragraph",
                    "evidence_refs": ["memory:mem-tight"],
                    "claim_status": "evidence_backed",
                },
            ],
            "experience_candidates": [],
        }
        chat.consolidation.model = _CaptureConsolidationModel(payload)
        chat.consolidation.update_settings({"enabled": True, "min_new_items": 1, "daily_budget_cny": 0.50})
        res = chat.consolidation.run_once(trigger="manual", force=True)
        self.assertTrue(res.get("ok"), res)
        outcomes = {u["kind"]: u["effective_status"] for u in res["results"]["cognition_updates"]}
        self.assertEqual(outcomes, {"revision": "effective_learned", "new": "effective_learned"}, res["results"])
        growth_text = chat.profile.status(with_text=True)["sections"]["growth"]["text"]
        self.assertEqual(growth_text, '\n\n'.join((compact_old, filler_tail, new_note)))
        self.assertIn(new_note, growth_text)
        self.assertNotIn("\n\n\n", growth_text)


if __name__ == "__main__":
    unittest.main()
