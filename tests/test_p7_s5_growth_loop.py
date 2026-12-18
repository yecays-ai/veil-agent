"""Dream 认知巩固的 growth 主闭环测试（假模型、离线）。

保留两条真实入口断言：有据事实写入 facts、growth 接近上限时先压缩再写入。
P7 独立经验注入与反馈账本已退役，本文件不再覆盖那套链路。
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from veil.brain.memory_agent import Memory
from veil.brain.storage import brain_events, brain_writer, veil_brain
from veil.core.veil_agent import Budget, Chat, Store, load_character
from tests.test_learned_context import add_note

ROLE = "peter"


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


def _write_character(root: Path, role: str = ROLE):
    char_dir = root / "characters" / role
    char_dir.mkdir(parents=True, exist_ok=True)
    (root / "persona").mkdir(exist_ok=True)
    (root / "persona" / f"{role}.md").write_text(f"Fictional persona for {role}.", encoding="utf-8")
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
enabled = false
''',
        encoding="utf-8",
    )
    return load_character(root, role)


def model_result(payload):
    return lambda messages, **kwargs: (json.dumps(payload, ensure_ascii=False), 100, 80, 0, "stop")


class GrowthSedimentationTests(unittest.TestCase):
    def build_chat(self, source):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        _init_db(root / "data" / ROLE / "brain.db", [source])
        cfg = _write_character(root)
        store = Store(root / "data")
        budget = Budget(store, daily=Decimal("10"), monthly=Decimal("300"))
        memory = Memory(cfg, store, budget, None)
        self.addCleanup(memory.__exit__, None, None, None)
        return Chat(cfg, store, budget, None, memory=memory)

    def test_fact_from_real_user_source_does_not_need_lexical_or_semantic_approval(self):
        chat = self.build_chat({
            "id": "mem-fact",
            "title": "Sunday boundary",
            "body": "Lan said she keeps Sundays free from work calls.",
            "user_quote": "I keep Sundays free from work calls.",
        })
        fact_text = "Lan 周日不接工作电话。"
        chat.consolidation.model = model_result({
            "cognition_updates": [{
                "kind": "rewrite", "section": "facts", "text": fact_text,
                "replace_old_text": "", "reason": "Lan explicitly stated the boundary",
                "evidence_refs": ["memory:mem-fact"], "claim_status": "evidence_backed",
            }],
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

    def test_tight_growth_budget_rewrites_section_and_collapses_blank_lines(self):
        chat = self.build_chat({
            "id": "mem-tight",
            "title": "成长区精简整理",
            "body": "经历整理时当 growth 接近上限，可以先精简合并旧段落，再写入新的成长总结。",
            "user_quote": "growth 满了要先精简合并再写新的",
        })
        filler_old = "Old repeated note: " + ("word " * 560) + "end."
        filler_tail = "Keep tail: " + ("item " * 20) + "ok."
        add_note(chat.profile, 'growth', filler_old)
        add_note(chat.profile, 'growth', filler_tail)
        new_note = "New lesson: " + ("step " * 25) + "done."
        compact_old = "Condensed old note: run checks before shipping."
        payload = {
            "cognition_updates": [
                {
                    "kind": "rewrite",
                    "section": "growth",
                    "text": "\n\n\n".join((compact_old, filler_tail, new_note)),
                    "reason": "compress the old paragraph to make room for the new takeaway",
                    "evidence_refs": ["memory:mem-tight"],
                    "claim_status": "evidence_backed",
                },
            ],
        }
        chat.consolidation.model = model_result(payload)
        chat.consolidation.update_settings({"enabled": True, "min_new_items": 1, "daily_budget_cny": 0.50})
        res = chat.consolidation.run_once(trigger="manual", force=True)
        self.assertTrue(res.get("ok"), res)
        outcomes = {u["kind"]: u["effective_status"] for u in res["results"]["cognition_updates"]}
        self.assertEqual(outcomes, {"rewrite": "effective_learned"}, res["results"])
        growth_text = chat.profile.status(with_text=True)["sections"]["growth"]["text"]
        self.assertEqual(growth_text, '\n\n'.join((compact_old, filler_tail, new_note)))


if __name__ == "__main__":
    unittest.main()
