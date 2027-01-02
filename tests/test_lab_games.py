import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from veil.life.lab_games import LabGames
from veil.server.web_agent import start_server


class LabGameTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(self.temp.cleanup)
        self.lab = Path(self.temp.name) / 'lab'
        self.game = self.lab / 'spider'
        self.game.mkdir(parents=True)
        (self.game / 'index.html').write_text('<html><head></head><body>Play</body></html>', encoding='utf-8')
        self.service = LabGames(self.lab.parent, 9000)
        self.url = self.service.open('lab/spider/index.html')
        self.capability = urlsplit(self.url).path.split('/')[2]

    def score(self, round_id='round_0001', **changes):
        row = {'game_id': 'spider/index.html', 'round_id': round_id, 'score': 10,
               'duration_ms': 5000, 'ending': 'Victory', 'ended_at': '2026-10-30T12:00:00Z'}
        row.update(changes)
        return json.dumps(row).encode()

    def test_nested_static_resources_stay_in_game_folder(self):
        scripts = self.game / 'js'
        scripts.mkdir()
        (scripts / 'game.js').write_text('window.started = true', encoding='utf-8')
        body, mime = self.service.resource(self.capability, 'js/game.js')
        self.assertIn(b'window.started', body)
        self.assertIn('javascript', mime)
        with self.assertRaises(ValueError):
            self.service.resource(self.capability, '../notes.txt')

    def test_same_round_id_in_another_game_entry_is_distinct(self):
        (self.game / 'bonus.html').write_text('<html><body>Bonus</body></html>', encoding='utf-8')
        bonus = urlsplit(self.service.open('lab/spider/bonus.html')).path.split('/')[2]
        self.service.save(self.capability, self.score())
        self.assertEqual(self.service.save(bonus, self.score(game_id='spider/bonus.html', ending='x' * 4000, score=10**10, duration_ms=90_000_000))['duplicate'], False)
        self.assertEqual(len((self.game / 'scores.jsonl').read_text().splitlines()), 2)

    def test_entry_url_encodes_special_characters(self):
        (self.game / '游戏 #1.html').write_text('<html><body>Game</body></html>', encoding='utf-8')
        link = self.service.open('lab/spider/游戏 #1.html')
        self.assertIn('%23', link)
        self.assertNotIn('游戏', link)

    def test_custom_lab_root_keeps_legacy_game_ids_and_rejects_root_scores(self):
        custom = self.lab.parent / 'experiments'
        (custom / 'spider').mkdir(parents=True)
        (custom / 'spider' / 'index.html').write_text('<html></html>', encoding='utf-8')
        (custom / 'index.html').write_text('<html></html>', encoding='utf-8')
        manager = LabGames(self.lab.parent, 9000, 'experiments')
        link = manager.open('experiments/spider/index.html')
        capability = urlsplit(link).path.split('/')[2]
        self.assertEqual(manager._entry(capability)[2], 'spider/index.html')
        with self.assertRaises(ValueError):
            manager.open('experiments/index.html')

    def test_short_write_rolls_back_and_next_round_can_save(self):
        import os
        real_write = os.write
        def short_write(fd, data):
            real_write(fd, data[:5])
            return 5
        with patch('veil.life.lab_games.os.write', side_effect=short_write):
            with self.assertRaises(OSError):
                self.service.save(self.capability, self.score())
        self.assertEqual((self.game / 'scores.jsonl').read_bytes(), b'')
        self.assertFalse(self.service.save(self.capability, self.score())['duplicate'])

    def test_blank_lines_in_scores_log_do_not_block_saving_or_dedup(self):
        log = self.game / 'scores.jsonl'
        log.write_bytes(self.score('round_0001') + b'\n\n   \n')
        self.assertTrue(self.service.save(self.capability, self.score('round_0001'))['duplicate'])
        self.assertFalse(self.service.save(self.capability, self.score('round_0002'))['duplicate'])

    def test_invalid_scores_and_links_do_not_modify_other_files(self):
        other = self.game / 'notes.txt'
        other.write_text('keep', encoding='utf-8')
        for body in (self.score(game_id='../notes.txt'), self.score(score=True),
                     self.score(score=float('inf')), self.score(round_id='../escape')):
            with self.assertRaises(ValueError):
                self.service.save(self.capability, body)
        self.assertEqual(other.read_text(), 'keep')
        self.assertFalse((self.game / 'scores.jsonl').exists())
        with self.assertRaises(ValueError):
            self.service.resource(self.capability, '../notes.txt')
        target = Path(self.temp.name) / 'outside.jsonl'
        target.write_text('private')
        try:
            (self.game / 'scores.jsonl').symlink_to(target)
        except OSError:
            self.skipTest('symlink creation is unavailable')
        with self.assertRaises(OSError):
            self.service.save(self.capability, self.score())
        self.assertEqual(target.read_text(), 'private')

    def test_http_entry_score_receipt_and_cross_origin_rejection(self):
        hub = SimpleNamespace(game_manager=None)
        server = start_server(hub, 'private-chat-token', 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        hub.game_manager = LabGames(self.lab.parent, server.server_address[1])
        url = hub.game_manager.open('lab/spider/index.html')
        try:
            with urlopen(url) as response:
                self.assertEqual(response.headers.get_content_type(), 'text/html')
                self.assertIn(b'veil-score.js', response.read())
        except URLError as exc:
            if isinstance(exc.reason, PermissionError):
                self.skipTest('Loopback connections are blocked in this environment')
            raise
        (self.game / 'js').mkdir()
        (self.game / 'js' / 'game.js').write_text('window.playable = true', encoding='utf-8')
        with urlopen(url.rsplit('/', 1)[0] + '/js/game.js') as response:
            self.assertIn(b'window.playable', response.read())
        special = '游戏 #1 - 100% - literal %20.html'
        (self.game / special).write_text('<html><body>Play named game</body></html>', encoding='utf-8')
        special_url = hub.game_manager.open('lab/spider/' + special)
        with urlopen(special_url) as response:
            self.assertIn(b'Play named game', response.read())
        script = 'game %20 script.js'
        (self.game / 'js' / script).write_text('window.namedScript = true', encoding='utf-8')
        with urlopen(special_url.rsplit('/', 1)[0] + '/js/' + quote(script)) as response:
            self.assertIn(b'window.namedScript', response.read())
        score_url = url.rsplit('/', 1)[0] + '/score'
        origin = f'http://127.0.0.1:{server.server_address[1]}'
        request = Request(score_url, self.score(), {'Content-Type': 'application/json', 'Origin': origin},
                          method='POST')
        with urlopen(request) as response:
            self.assertEqual(json.load(response)['duplicate'], False)
        with urlopen(request) as response:
            self.assertEqual(json.load(response)['duplicate'], True)
        wrong = Request(score_url, self.score('round_0002'),
                        {'Content-Type': 'application/json', 'Origin': 'https://evil.invalid'}, method='POST')
        with self.assertRaises(HTTPError) as error:
            urlopen(wrong)
        self.assertEqual(error.exception.code, 403)
        log = self.game / 'scores.jsonl'
        self.assertEqual(len(log.read_text().splitlines()), 1)
        second = Request(score_url, self.score('round_0002', score=20), request.headers, method='POST')
        with urlopen(second) as response:
            self.assertEqual(json.load(response), {'ok': True, 'duplicate': False})

        # A new service instance must read the pre-existing scores, not duplicate them.
        hub.game_manager = LabGames(self.lab.parent, server.server_address[1])
        new_url = hub.game_manager.open('lab/spider/index.html').rsplit('/', 1)[0] + '/score'
        replay = Request(new_url, self.score(), request.headers, method='POST')
        with urlopen(replay) as response:
            self.assertEqual(json.load(response), {'ok': True, 'duplicate': True})
        self.assertEqual([json.loads(line)['score'] for line in log.read_text().splitlines()], [10, 20])


if __name__ == '__main__':
    unittest.main()
