"""P2-A: same-ID export stays Ombre-readable and keeps deletion tombstones."""
import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path

from veil.brain.storage import brain_export, brain_writer, veil_brain


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'brain.db'
        c = sqlite3.connect(self.db)
        c.executescript(veil_brain.SCHEMA)
        brain_writer.ensure_schema(c)
        raw = '---\nid: m1\ntitle: One\n---\nbody one\n'
        c.execute(
            "INSERT INTO memories(id,bucket,file_rel,title,name,body,body_sha256,"
            "raw_markdown,raw_sha256,frontmatter_raw,frontmatter_json,created,importance,extra_json) "
            "VALUES('m1','dynamic','dynamic/m1.md','One','One','body one\n',?,?,?,'','{}','2026-11-24',5,'{}')",
            (veil_brain.sha256_text('body one\n'), raw, veil_brain.sha256_text(raw)))
        blob = struct.pack('<1024f', *([0.1] * 1024))
        c.execute(
            'INSERT INTO vectors(memory_id,dim,vector,vector_sha256,updated_at,content_hash) '
            'VALUES(?,?,?,?,?,?)',
            ('m1', 1024, blob, veil_brain.sha256_bytes(blob), 't', ''))
        c.execute(
            "INSERT INTO versions(memory_id,time,operation_reason,why_remembered,fields_json,"
            "old_content,old_sha256,source_index) VALUES('m1','t','edit','','[\"content\"]','old',?,0)",
            (veil_brain.sha256_text('old'),))
        c.execute(
            "INSERT INTO sidecar_events(memory_id,kind,time,to_id,via,raw_json) "
            "VALUES('m1','link','t','m0','','{\"memory_id\":\"m1\",\"kind\":\"link\",\"to\":\"m0\"}')")
        c.execute('INSERT INTO tombstones VALUES (?,?,?)', ('gone', '2026-11-24', 'h'))
        c.commit()
        c.close()

    def test_export_has_same_ids_and_minimal_tombstone(self):
        out = self.root / 'export'
        manifest = brain_export.export_vault(self.db, out)
        self.assertEqual(manifest['memories'], 1)
        self.assertEqual(manifest['versions'], 1)
        self.assertEqual(manifest['sidecar'], 1)
        self.assertEqual(manifest['tombstones'], 1)
        self.assertTrue((out / 'memory' / 'dynamic' / 'm1.md').is_file())
        gone = json.loads((out / 'brain-tombstones.jsonl').read_text(encoding='utf-8'))
        self.assertEqual(gone['memory_id'], 'gone')
        self.assertNotIn('body', gone)
        emb = sqlite3.connect(str(out / 'memory' / 'embeddings.db'))
        self.assertEqual(emb.execute('SELECT COUNT(*) FROM embeddings').fetchone()[0], 1)
        emb.close()


if __name__ == '__main__':
    unittest.main()
