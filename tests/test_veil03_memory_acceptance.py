"""VEIL-03 end-to-end acceptance, isolation, visibility, lock protection, and version restore tests.

All tests run strictly offline in isolated TemporaryDirectory fixtures with zero paid API calls
and zero access to real user data.
"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from veil.brain import brain_p4_api
from veil.brain.learned_context import LearnedContext
from veil.brain.memory_agent import Memory
from veil.brain.memory_native import NativeMemoryTools
from veil.brain.recall import brain_retrieval
from veil.brain.storage import brain_read, brain_writer, veil_brain
from veil.brain.storage.brain_authority import Sidecar
from veil.brain.storage.brain_read import BrainRead
from veil.core.veil_agent import Budget, Character, Chat, Store

ROOT = Path(__file__).resolve().parent.parent


def _make_cfg(role_id='role_a', name='RoleA', *, events_enabled=False):
    provider = {
        'model': 'fake-chat', 'max_input_tokens': 20000,
        'input_cny_per_million': Decimal(2), 'output_cny_per_million': Decimal(8),
        'cached_input_cny_per_million': Decimal(1),
    }
    mem_cfg = {
        'enabled': True,
        'model': 'fake-embedding',
        'mode': 'native',
        'retrieval': {'backend': 'brain', 'weight_vector': 0.0, 'weight_keyword': 1.0},
        'recall': {'enabled': True, 'association_enabled': False, 'cooldown_turns': 0},
    }
    if events_enabled:
        mem_cfg['events'] = {'enabled': True}
    return Character(role_id, name, 'You are a test persona.', 20, 1024, provider, 'fake-chat', mem_cfg)


def _offline_memory(store, cfg):
    mem = Memory(cfg, store, Budget(store), Mock())
    mem.embedder = lambda: None  # strictly offline keyword fallback, zero network
    return mem


def _extract_native_id(text):
    m = re.search(r'(?:Memory ID:|新建→|feel→|合并→|钉选→|id[=:\s]+)\s*([a-zA-Z0-9_-]+)', text)
    if not m:
        raise AssertionError(f'Could not extract memory ID from: {text!r}')
    return m.group(1)


class Veil03AcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root)
        self.cfg = _make_cfg('alpha', 'Alpha')

    def test_e2e_recall_reaches_actual_model_payload_and_respects_disqualification(self):
        """Mandatory E2E check: recall hit enters actual model request; archived/hidden control never does."""
        mem = _offline_memory(self.store, self.cfg)
        native = NativeMemoryTools(mem)
        permitted_phrase = 'UNIQUE_SILVER_LANTERN_TOKEN_9812'
        forbidden_phrase = 'FORBIDDEN_ARCHIVED_SECRET_7741'

        res_ok, state_ok, _ = native.invoke('hold', {
            'title': 'Silver Lantern Note',
            'content': f'We hung the {permitted_phrase} near the window.',
            'importance': 8,
        })
        self.assertEqual(state_ok, '成功')
        ok_id = _extract_native_id(res_ok)

        res_bad, state_bad, _ = native.invoke('hold', {
            'title': 'Archived Lantern Note',
            'content': f'Old secret {forbidden_phrase} near the lantern.',
            'importance': 9,
        })
        self.assertEqual(state_bad, '成功')
        bad_id = _extract_native_id(res_bad)
        with closing(brain_writer.connect_write(mem.brain_authority.db_path)) as db:
            with brain_writer._write_tx(db):
                brain_writer.apply_set_state(db, bad_id, archived=True, reason='control archive')
        mem.opening = []  # force recall (not opening) to carry the permitted phrase

        captured_payloads = []

        def fake_model(messages, *args, **kwargs):
            captured_payloads.append(json.dumps(messages, ensure_ascii=False))
            return 'acknowledged', 50, 10, 0

        chat = Chat(self.cfg, self.store, Budget(self.store), fake_model, mem)
        chat.send('Tell me about the window silver lantern')
        self.assertEqual(len(captured_payloads), 1)
        self.assertIn(permitted_phrase, captured_payloads[0])
        self.assertNotIn(forbidden_phrase, captured_payloads[0])

        # Disqualify the permitted memory and prove it disappears from the next model payload.
        with closing(brain_writer.connect_write(mem.brain_authority.db_path)) as db:
            with brain_writer._write_tx(db):
                brain_writer.apply_set_state(db, ok_id, archived=True, reason='disqualify')
        mem.opening = []
        chat.send('Tell me again about the window silver lantern')
        self.assertEqual(len(captured_payloads), 2)
        self.assertNotIn(permitted_phrase, captured_payloads[1])
        self.assertNotIn(forbidden_phrase, captured_payloads[1])

    def test_isolated_process_db_query_events_sorting_and_visibility(self):
        """Fresh process with NO Chat/Hub/model/network opens a DB with native continuation table."""
        legacy_db = self.root / 'legacy_brain.db'
        with closing(sqlite3.connect(str(legacy_db))) as db:
            db.executescript("""
                CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE memories(
                    id TEXT PRIMARY KEY, title TEXT, name TEXT, created TEXT, last_active TEXT,
                    type TEXT, bucket TEXT, importance REAL, pinned INTEGER,
                    why_remembered TEXT, body TEXT, body_sha256 TEXT, raw_markdown TEXT,
                    vector_state TEXT DEFAULT 'ready', is_tombstone INTEGER DEFAULT 0, is_deleted INTEGER DEFAULT 0
                );
                CREATE TABLE relations(memory_id TEXT, ord INTEGER, target_id TEXT, type TEXT);
                CREATE TABLE sidecar_state(
                    memory_id TEXT PRIMARY KEY, locked INTEGER DEFAULT 0, links_json TEXT DEFAULT '[]',
                    sources_json TEXT DEFAULT '[]', merged_into TEXT DEFAULT '', lan_edited TEXT DEFAULT '',
                    peter_after_lan TEXT DEFAULT ''
                );
                CREATE TABLE versions(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, memory_id TEXT, time TEXT,
                    operation_reason TEXT, old_content TEXT, old_sha256 TEXT
                );
            """)
            db.execute(
                "INSERT INTO memories(id,title,name,created,last_active,type,bucket,importance,pinned,"
                "why_remembered,body,body_sha256,raw_markdown) VALUES "
                "('m_tz_late','Late TZ','Late TZ','2026-11-05T10:00:00+00:00','2026-11-05T10:00:00+00:00',"
                "'memory','dynamic',7,0,'why','body late','s1','raw1'),"
                "('m_tz_early','Early TZ','Early TZ','2026-11-05T17:00:00+08:00','2026-11-05T17:00:00+08:00',"
                "'memory','dynamic',7,0,'why','body early','s2','raw2'),"
                "('m_bad_date','Invalid Date','Invalid Date','not-a-date','not-a-date',"
                "'memory','dynamic',5,0,'','body invalid','s3','raw3'),"
                "('m_arch','Archived Item','Archived Item','2026-11-06','2026-11-06',"
                "'archived','archive',9,1,'admin only note','archived body','s4','raw4')"
            )
            db.execute("INSERT INTO sidecar_state(memory_id, locked, lan_edited) VALUES ('m_tz_late', 1, '2026-11-05T11:00:00')")
            db.commit()

        before_hash = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
        script = f"""
import json, sys
from pathlib import Path
from veil.brain.storage.brain_read import BrainRead, query_library
from veil.brain.storage.primitives import created_key, recall_visible, public_memory_visible

assert 'veil.core.veil_agent' not in sys.modules
assert 'veil.server.web_agent' not in sys.modules

db = Path({str(legacy_db)!r})
active = query_library(db, status='active', sort='created', limit=20)
all_res = query_library(db, status='all', sort='created', limit=20)
with BrainRead(db) as reader:
    missing_event = reader.event('ev-missing')
    row_arch = reader.memory('m_arch')
    row_late = reader.memory('m_tz_late')

assert created_key('2026-11-05T10:00:00+00:00') > created_key('2026-11-05T17:00:00+08:00')
assert created_key('2026-11-05')[0] == 0 and created_key('not-a-date')[0] == 1
assert recall_visible(row_arch) is False
assert public_memory_visible(row_arch) is False
assert recall_visible(row_late) is True
assert missing_event is None
assert 'm_arch' not in [i['memory_id'] for i in active['items']]
assert 'm_arch' in [i['memory_id'] for i in all_res['items']]
late_admin = next(i for i in active['items'] if i['memory_id'] == 'm_tz_late')
assert late_admin['locked'] is True
assert late_admin['lan_edited'] == '2026-11-05T11:00:00'
print(json.dumps({{'active': len(active['items']), 'all': len(all_res['items'])}}))
"""
        res = subprocess.run(
            [sys.executable, '-c', script],
            cwd=str(ROOT), capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout.strip().splitlines()[-1])
        self.assertEqual(data, {'active': 3, 'all': 4})
        self.assertEqual(hashlib.sha256(legacy_db.read_bytes()).hexdigest(), before_hash)

    def test_scenario_1_save_recall_and_admin_page_point_to_same_record(self):
        mem = _offline_memory(self.store, self.cfg)
        native = NativeMemoryTools(mem)
        out, state, _ = native.invoke('hold', {
            'title': 'Observatory Walk',
            'content': 'We watched the autumn meteor shower from the observatory hill.',
            'importance': 8,
            'why_remembered': 'shared night sky memory',
        })
        self.assertEqual(state, '成功')
        mid = _extract_native_id(out)

        mem.opening = []
        ctx = mem.context('observatory meteor shower')
        self.assertTrue(any(mid in m.get('content', '') for m in ctx))

        hub = SimpleNamespace(chat=SimpleNamespace(memory=mem, cfg=self.cfg, store=self.store))
        before_bytes = Path(mem.brain_authority.db_path).read_bytes()
        lib = brain_p4_api.library(hub, {'id': [mid]})
        self.assertEqual(Path(mem.brain_authority.db_path).read_bytes(), before_bytes)
        self.assertEqual(len(lib['items']), 1)
        item = lib['items'][0]
        self.assertEqual(item['memory_id'], mid)
        self.assertEqual(item['title'], 'Observatory Walk')
        self.assertIn('autumn meteor shower', item['body'])
        self.assertEqual(item['why'], 'shared night sky memory')

    def test_scenario_2_user_edit_and_lock_protect_across_trace_experience_events_and_learned(self):
        """User edit & lock block trace, ExperienceMemory candidates, EventMemory close/rewrite, and LearnedContext/ProfileMaintenance."""
        cfg = _make_cfg('alpha_lock', 'AlphaLock', events_enabled=True)
        mem = _offline_memory(self.store, cfg)
        mid = mem.created_id(mem.call('hold', {
            'title': 'Tea Ritual', 'content': 'Original tea note.', 'importance': 7,
        }))
        db_path = mem.brain_authority.db_path
        rev0 = brain_read.memory_revision(db_path, mid, full=True)

        # User edits, records source, and locks the memory.
        with closing(brain_writer.connect_write(db_path)) as db:
            with brain_writer._write_tx(db):
                brain_writer.apply_update_memory(
                    db, mid, {'body': 'User curated tea note.', 'title': 'Tea Ritual', 'expected_sha256': rev0},
                    operation_reason='user panel edit',
                )
                brain_writer.add_source(db, mid, 'panel-edit')
                brain_writer.apply_sidecar(db, {'memory_id': mid, 'kind': 'lan_edit'})
                brain_writer.apply_sidecar(db, {'memory_id': mid, 'kind': 'lock'})

        # 1. Native trace refuses locked memory.
        native = NativeMemoryTools(mem)
        _, state, _ = native.invoke('trace_mem', {
            'bucket_id': mid, 'content': 'Automated overwrite attempt', 'edit_reason': 'auto',
        })
        self.assertEqual(state, '被拒绝')

        # 2. Direct hold(link_to=locked) without a new title is also refused; original body untouched.
        _, link_state, _ = native.invoke('hold', {
            'link_to': mid, 'content': 'Attempted append to locked memory',
        })
        self.assertEqual(link_state, '被拒绝')
        self.assertEqual(mem.content_for(mid), 'User curated tea note.')

        # 3. EventMemory refuses to overwrite or close a locked event memory.
        with closing(brain_writer.connect_write(db_path)) as db:
            with brain_writer._write_tx(db):
                from veil.brain.storage import brain_events
                brain_events.upsert_event(db, {
                    'event_id': 'ev-tea', 'title': 'Tea Ritual', 'memory_id': mid,
                    'status': 'open', 'created_at': '2026-11-01T10:00:00+08:00',
                    'last_saved_at': '2026-11-01T10:00:00+08:00', 'stage_count': 1,
                }, commit=False, ensure=False)
        events = mem.event_memory()
        outcome = events.close_event('ev-tea', 'dream tried to close')
        self.assertEqual(outcome, 'locked')

        # 4. LearnedContext + ProfileMaintenance sovereignty guard blocks overwriting user-locked relationship item
        #    and protects user-authored sections on generic profile_edit.
        profile = LearnedContext(self.root, cfg.id, {
            'file': 'learned-context.json', 'max_bytes': 4000,
        }, cfg=cfg)
        saved = profile.save_relationship([
            {'id': 'rel-tea', 'text': 'Lan prefers oolong tea in the evening.', 'locked': True,
             'status': 'confirmed', 'source': 'user', 'sources': [f'memory:{mid}']},
        ])
        self.assertTrue(saved['relationship']['items'][0]['locked'])
        msg, p_state, _ = profile.profile_edit({
            'section': 'relationship',
            'ops': [{'op': 'replace', 'id': 'rel-tea', 'text': 'Dream tried to overwrite tea preference.',
                     'sources': [f'memory:{mid}']}],
        })
        self.assertEqual(p_state, '被拒绝', msg)
        self.assertIn('locked', msg.lower())
        current_rel = profile.read()['relationship']['items']
        self.assertEqual(current_rel[0]['text'], 'Lan prefers oolong tea in the evening.')
        self.assertTrue(current_rel[0]['locked'])
        # Also verify profile_edit protects user-saved facts without explicit approval.
        profile.save_section('facts', 'Lan drinks oolong tea.')
        fact_id = json.loads(profile.profile_manifest({'section': 'facts'})[0])['sections']['facts']['entries'][0]['id']
        _, fact_state, _ = profile.profile_edit({'section': 'facts', 'ops': [
            {'op': 'replace', 'id': fact_id, 'text': 'Lan only drinks espresso.'},
        ]})
        self.assertEqual(fact_state, '被拒绝')
        self.assertEqual(profile.read()['facts']['text'], 'Lan drinks oolong tea.')

        # 5. Memory body, lock, sources, and recoverable version history all remain intact.
        with BrainRead(db_path) as reader:
            row = reader.memory(mid)
            st = reader.state(mid)
            vers = reader.versions(mid)
        self.assertEqual(row['body'], 'User curated tea note.')
        self.assertTrue(st['locked'])
        self.assertTrue(bool(st['lan_edited']))
        self.assertTrue(any(s.get('via') == 'panel-edit' for s in st['sources']))
        self.assertGreaterEqual(len(vers), 1)
        self.assertEqual(vers[0]['old_content'], 'Original tea note.')

    def test_scenario_3_two_window_optimistic_lock_conflict_and_reload(self):
        mem = _offline_memory(self.store, self.cfg)
        mid = mem.created_id(mem.call('hold', {'title': 'Shared Doc', 'content': 'v1 body'}))
        db_path = mem.brain_authority.db_path

        rev_a = brain_read.memory_revision(db_path, mid, full=True)
        rev_b = brain_read.memory_revision(db_path, mid, full=True)
        self.assertEqual(rev_a, rev_b)
        self.assertTrue(rev_a.startswith('v2:'))

        mem.call('trace_mem', {
            'bucket_id': mid, 'content': 'Window A body', 'title': 'Shared Doc',
            'edit_reason': 'win A', 'expected_sha256': rev_a,
        })

        with self.assertRaises(brain_writer.WriteConflict):
            mem.call('trace_mem', {
                'bucket_id': mid, 'content': 'Window B body', 'title': 'Shared Doc',
                'edit_reason': 'win B', 'expected_sha256': rev_b,
            })

        with BrainRead(db_path) as reader:
            self.assertEqual(reader.memory(mid)['body'], 'Window A body')
        rev_b_fresh = brain_read.memory_revision(db_path, mid, full=True)
        self.assertNotEqual(rev_b_fresh, rev_b)
        mem.call('trace_mem', {
            'bucket_id': mid, 'content': 'Window B merged body', 'title': 'Shared Doc',
            'edit_reason': 'win B retry', 'expected_sha256': rev_b_fresh,
        })
        with BrainRead(db_path) as reader:
            self.assertEqual(reader.memory(mid)['body'], 'Window B merged body')

    def test_scenario_4_delete_lifecycle_raw_and_product_search_and_real_version_restore(self):
        """Verify BOTH raw search and product entry filter pending/erased deletes without test masking, plus real version restore."""
        mem = _offline_memory(self.store, self.cfg)
        native = NativeMemoryTools(mem)
        mid = mem.created_id(mem.call('hold', {'title': 'Ephemeral Lantern', 'content': 'Ephemeral lantern original.'}))
        db_path = mem.brain_authority.db_path
        with closing(brain_writer.connect_write(db_path)) as db:
            with brain_writer._write_tx(db):
                brain_writer.add_source(db, mid, 'chat-save')

        # 1. Pending delete request: BOTH raw search (no refresh_visibility in test!) AND product entry hide mid.
        native._save_delete_request({'request_id': 'del-1', 'memory_id': mid, 'status': 'pending'})
        raw_hits, _ = brain_retrieval.search_rows(
            db_path, 'Ephemeral lantern', limit=8,
            settings={**brain_retrieval.DEFAULTS, 'weight_vector': 0.0, 'weight_keyword': 1.0},
        )
        self.assertNotIn(mid, [r['id'] for r in raw_hits])
        self.assertNotIn(mid, [r['id'] for r in mem.search('Ephemeral lantern')])
        tool_text, tool_state, _ = native.invoke('recall', {'query': 'Ephemeral lantern'})
        self.assertEqual(tool_state, '成功')
        self.assertNotIn(mid, tool_text)
        mem.opening = []
        self.assertNotIn('Ephemeral lantern', str(mem.context('Ephemeral lantern')))

        # 2. Rejecting delete request restores visibility in BOTH raw search and product entry.
        native._save_delete_request({'request_id': 'del-1', 'memory_id': mid, 'status': 'rejected'})
        self.assertIn(mid, [r['id'] for r in mem.search('Ephemeral lantern')])
        tool_text2, _, _ = native.invoke('recall', {'query': 'Ephemeral lantern'})
        self.assertIn(mid, tool_text2)

        # 3. Edit + lock, then ACTUALLY EXECUTE panel_restore_version and verify restored body, versions, and protection state!
        rev1 = brain_read.memory_revision(db_path, mid, full=True)
        mem.call('trace_mem', {
            'bucket_id': mid, 'content': 'Ephemeral lantern edited v2.',
            'edit_reason': 'edit v2', 'expected_sha256': rev1,
        })
        Sidecar(self.store, self.cfg.id).set_locked(mid, True)
        rev2 = brain_read.memory_revision(db_path, mid, full=True)
        ok, msg = native.panel_restore_version(mid, 0, expected_sha256=rev2)
        self.assertTrue(ok, msg)
        with BrainRead(db_path) as reader:
            restored_row = reader.memory(mid)
            restored_state = reader.state(mid)
            vers = reader.versions(mid)
        self.assertEqual(restored_row['body'], 'Ephemeral lantern original.')
        self.assertGreaterEqual(len(vers), 2)
        self.assertTrue(any('edited v2' in (v.get('old_content') or '') for v in vers))
        self.assertTrue(restored_state['locked'])
        self.assertTrue(any(s.get('via') == 'chat-save' for s in restored_state['sources']))

        # 4. Confirm delete & physically erase -> absent from raw search, native search, recall, and DB.
        self.assertTrue(mem.erase(mid))
        self.assertIsNone(mem.content_for(mid))
        self.assertEqual(mem.search('Ephemeral lantern'), [])
        tool_text3, _, _ = native.invoke('recall', {'query': 'Ephemeral lantern'})
        self.assertNotIn(mid, tool_text3)
        self.assertNotIn('Ephemeral lantern', str(mem.context('Ephemeral lantern')))

    def test_scenario_6_two_roles_isolated_offline_and_restart_consistent(self):
        cfg_a = _make_cfg('role_one', 'RoleOne')
        cfg_b = _make_cfg('role_two', 'RoleTwo')
        mem_a = _offline_memory(self.store, cfg_a)
        mem_b = _offline_memory(self.store, cfg_b)

        id_a = mem_a.created_id(mem_a.call('hold', {'title': 'Secret A', 'content': 'ONLY_ROLE_ONE_KITE'}))
        id_b = mem_b.created_id(mem_b.call('hold', {'title': 'Secret B', 'content': 'ONLY_ROLE_TWO_BOAT'}))
        with closing(brain_writer.connect_write(mem_a.brain_authority.db_path)) as db:
            with brain_writer._write_tx(db):
                brain_writer.apply_update_memory(
                    db, id_a, {'body': 'ONLY_ROLE_ONE_KITE_V2'}, operation_reason='v2',
                )

        self.assertIsNone(mem_b.content_for(id_a))
        self.assertIsNone(mem_a.content_for(id_b))
        self.assertNotIn('ONLY_ROLE_ONE_KITE', str(mem_b.context('ONLY_ROLE_ONE_KITE')))
        self.assertNotIn('ONLY_ROLE_TWO_BOAT', str(mem_a.context('ONLY_ROLE_TWO_BOAT')))

        mem_a_restarted = _offline_memory(self.store, cfg_a)
        self.assertEqual(mem_a_restarted.content_for(id_a), 'ONLY_ROLE_ONE_KITE_V2')
        with BrainRead(mem_a_restarted.brain_authority.db_path) as reader:
            self.assertEqual(len(reader.versions(id_a)), 1)
        self.assertTrue(veil_brain.check_db(mem_a_restarted.brain_authority.db_path)['digest_ok'])


if __name__ == '__main__':
    unittest.main()
