import hashlib
import sqlite3
import tempfile
import unicodedata
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import graph_search
import search_server
from graphrag_core import compute_content_hash


class KMRerankAPITest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        db = self.root / 'graph.db'
        self.rows = []
        self.ids = []
        with closing(sqlite3.connect(db)) as writer, writer:
            writer.execute('CREATE TABLE note_graph_state(note_path TEXT, content_hash TEXT)')
            for i in range(101):
                rel = unicodedata.normalize('NFD', f'café-{i}.md')
                body = f'Retrieval evidence {i}'
                (self.root / rel).write_text(body, encoding='utf-8')
                writer.execute('INSERT INTO note_graph_state VALUES (?, ?)', (rel, compute_content_hash(body, {})))
                self.rows.append({'source_note': rel, 'entity': f'note {i}'})
                self.ids.append(hashlib.sha256(f'café-{i}.md'.encode()).hexdigest()[:16])
        self.db = db
        self.enterContext(patch.object(search_server, 'DEFAULT_VAULT_PATH', self.root))
        self.enterContext(patch.object(search_server, 'PUBLIC_MODE', False))
        state = search_server._load_runtime_state(db, self.root)
        self.addCleanup(state['conn'].close)
        for key, value in state.items():
            self.enterContext(patch.object(search_server.app.state, key, value, create=True))
        self.enterContext(patch.object(search_server._models_ready, 'wait', return_value=True))
        self.enterContext(patch.object(search_server, '_enqueue_query_log'))
        self.enterContext(patch.object(graph_search, 'hybrid_search', return_value=self.rows[:2]))
        self.model = self.root / 'local-model'
        self.model.mkdir()
        for filename in ('config.json', 'tokenizer.json', 'model.safetensors'):
            (self.model / filename).touch()
        self.enterContext(patch.dict('os.environ', {'GRAPHRAG_RERANKER_MODEL': 'BAAI/bge-reranker-base',
                                                   'GRAPHRAG_KM_RERANKER_MODEL': str(self.model)}))
        # the fake model folder has no real tokenizer: record a matching fingerprint (KURE usable) for these tests
        self.enterContext(patch.dict(graph_search._TOKENIZER_STATUS, {graph_search.kure_model_path(): {
            'source': 'encoder', 'st_path': 'x', 'tok_class': 'x', 'tok_probe': 'd81e3018b0e8a9e1',
            'tok_probe_expect': 'd81e3018b0e8a9e1', 'state': 'match', 'ok': True}}, clear=True))
        self.scorer = self.enterContext(patch.object(graph_search, 'predict_kure_logits', create=True))
        self.scorer.side_effect = lambda q, docs: [-float(d.rsplit(' ', 1)[-1]) - 1 for d in docs]
        self.client = TestClient(search_server.app)

    def search(self):
        response = self.client.get('/api/search', params={'q': 'retrieval', 'rerank': False})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def post(self, snapshot='stale', ids=None):
        return self.client.post('/api/rerank', json={
            'q': 'retrieval', 'snapshot_id': snapshot, 'ids': self.ids[:2] if ids is None else ids,
        })

    def test_search_returns_snapshot_and_nfc_note_ids(self):
        self.rows[1] = {'source_note': '../private.md', 'entity': 'out of scope'}
        with patch.object(graph_search, 'hybrid_search', return_value=self.rows[:3]):
            data = self.search()
        self.assertIsInstance(data.get('snapshot_id'), str)
        self.assertEqual(data['snapshot_id'], self.search()['snapshot_id'])
        self.assertEqual([(r.get('source_note'), r.get('note_id')) for r in data['results']],
                         [('café-0.md', self.ids[0]), ('café-2.md', self.ids[2])])

    def test_success_accepts_100_ids_from_snapshot_and_preserves_signed_scores(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        response = self.post(snap, list(reversed(self.ids[:100])))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'snapshot_id': snap, 'model': 'KURE-Reranker-nano',
                                          'scores': {key: -float(i) - 1 for i, key in enumerate(self.ids[:100])}})

    def test_stale_snapshot_after_index_write_rejected(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        with closing(sqlite3.connect(self.db)) as writer, writer:
            writer.execute('UPDATE note_graph_state SET content_hash = ? WHERE note_path = ?',
                           ('changed', self.rows[0]['source_note']))
        self.assertEqual(self.post(snap).status_code, 409)
        self.scorer.assert_not_called()

    def test_advertised_snapshot_is_invalidated_by_runtime_reactivation(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        new = search_server._load_runtime_state(self.db, self.root)
        self.addCleanup(new['conn'].close)
        search_server._replace_runtime_state(search_server.app, new)
        self.assertEqual(self.post(snap).status_code, 409)
        self.assertNotEqual(self.search().get('snapshot_id'), snap)

    def test_search_reports_the_snapshot_note_count_of_the_same_generation(self):
        # KM small-vault rule: the count of notes registered in this snapshot, not the rows returned.
        data = self.search()
        self.assertEqual(len(data['results']), 2)
        self.assertEqual(data.get('snapshot_note_count'), 101)

    def test_stale_index_keeps_new_search_rows_and_withholds_snapshot(self):
        # A note registered after the rerank index was loaded
        # (incremental update with reload_runtime=false) must not vanish from GET; the snapshot is just not offered.
        rel = 'new-note.md'
        (self.root / rel).write_text('Retrieval evidence new', encoding='utf-8')
        with closing(sqlite3.connect(self.db)) as writer, writer:
            writer.execute('INSERT INTO note_graph_state VALUES (?, ?)',
                           (rel, compute_content_hash('Retrieval evidence new', {})))
        rows = [self.rows[0], {'source_note': '../private.md', 'entity': 'out of scope'},
                {'source_note': rel, 'entity': 'new'}]
        with patch.object(graph_search, 'hybrid_search', return_value=rows):
            data = self.search()
        # a valid new relative path survives; an out-of-scope path is still dropped
        self.assertEqual([r.get('source_note') for r in data['results']], [self.rows[0]['source_note'], rel])
        self.assertIsNone(data.get('snapshot_id'))
        self.assertIsNone(data.get('snapshot_note_count'))

    def test_incremental_reload_keeps_requested_vault_root_and_index_dir(self):
        # Reload after /api/index/update?vault_path=X must keep root X.
        other = self.root / 'other-root'
        other.mkdir()
        idx = self.root / 'idx'
        idx.mkdir()
        search_server._index_update_lock.acquire()
        with patch.object(search_server, '_run_incremental_index_update', return_value={'total_changes': 1}), \
                patch.object(search_server, '_set_index_update_status'):
            search_server._execute_index_update_background(
                db_path=self.db, vault_path=other, index_dir=idx, use_llm=False,
                rebuild_embeddings=False, rebuild_entities=False, reload_runtime=True)
        self.addCleanup(lambda: search_server.app.state.conn.close())
        self.assertEqual(search_server.app.state.rerank_index.root, other.absolute())
        self.assertEqual(Path(search_server.app.state.index_dir), idx)

    def test_tokenizer_mismatch_switches_off_kure_only(self):
        # KM 2.0.2: benchmark-reranker fingerprint check ported — a wrong KURE tokenizer disables KURE, the server keeps serving.
        path = graph_search.kure_model_path()
        bad = {"model": path, "st_path": "x", "tok_class": "BertTokenizer", "tok_probe": "9494ddec67cc8ccf",
               "tok_probe_expect": "d81e3018b0e8a9e1", "ok": False}
        self.enterContext(patch.dict(graph_search._TOKENIZER_STATUS, {path: bad}))
        data = self.search()
        self.assertEqual(len(data['results']), 2)
        self.assertIsNone(data['snapshot_id'])
        self.assertEqual(data['kure_disabled'], 'tokenizer-mismatch')
        health = self.client.get('/health').json()
        self.assertEqual(health['kure_tokenizer']['tok_probe'], '9494ddec67cc8ccf')
        self.assertFalse(health['kure_tokenizer']['ok'])
        self.scorer.side_effect = graph_search.KureTokenizerMismatch('fingerprint')
        self.enterContext(patch.dict(graph_search._TOKENIZER_STATUS, {path: dict(bad, ok=True)}))
        snap = self.search()['snapshot_id']
        response = self.post(snap)
        self.assertEqual((response.status_code, response.json()['detail']), (503, 'KURE_tokenizer_mismatch'))

    def test_unverified_tokenizer_offers_no_snapshot(self):
        # A tokenizer that did not load is not usable until the encoder is checked.
        graph_search._TOKENIZER_STATUS.clear()
        data = self.search()
        self.assertIsNone(data['snapshot_id'])
        self.assertEqual(data['kure_disabled'], 'tokenizer-unverified')
        kt = self.client.get('/health').json()['kure_tokenizer']
        self.assertEqual((kt['state'], kt['ok']), ('unverified', None))

    def test_reload_forgets_kure_encoder_and_checks(self):
        graph_search._kure_encoder, graph_search._kure_encoder_path = object(), 'x'
        search_server._clear_model_caches()
        self.assertIsNone(graph_search._kure_encoder)
        self.assertEqual(graph_search._TOKENIZER_STATUS, {})

    def test_unknown_id_rejected_without_model_call(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        self.assertEqual(self.post(snap, [self.ids[0], '0123456789abcdef']).status_code, 404)
        self.scorer.assert_not_called()

    def test_invalid_count_and_duplicate_ids_rejected(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        for ids in ([], self.ids, [self.ids[0]] * 2):
            with self.subTest(size=len(ids)):
                self.assertEqual(self.post(snap, ids).status_code, 400)
        self.scorer.assert_not_called()

    def test_changed_file_and_symlink_are_not_ranked_under_a_snapshot(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        (self.root / self.rows[0]['source_note']).write_text('changed after indexing', encoding='utf-8')
        (self.root / self.rows[1]['source_note']).unlink()
        (self.root / self.rows[1]['source_note']).symlink_to(self.root / self.rows[2]['source_note'])
        for nid in self.ids[:2]:
            self.assertEqual(self.post(snap, [nid]).status_code, 409)
        self.scorer.assert_not_called()

    def test_rejects_invalid_model_output_without_partial_success(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        self.scorer.side_effect = None
        for invalid in ([-1], [-1, float('nan')], [-1, float('inf')], [-1, True]):
            with self.subTest(invalid=invalid):
                self.scorer.return_value = invalid
                self.assertEqual(self.post(snap).status_code, 502)

    def test_duplicate_json_keys_and_oversized_body_rejected(self):
        response = self.client.post('/api/rerank', headers={'Content-Type': 'application/json'},
                                    content='{"q":"other","q":"retrieval","snapshot_id":"stale","ids":[]}')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['detail'], 'bad_json')
        response = self.client.post('/api/rerank', headers={'Content-Type': 'application/json'},
                                    content=b' ' * (16 * 1024 + 1))
        self.assertEqual(response.status_code, 413)
        self.scorer.assert_not_called()

    def test_no_public_post_or_wrong_model_identity(self):
        snap = self.search().get('snapshot_id', 'not-returned')
        with patch.object(search_server, 'PUBLIC_MODE', True):
            self.assertEqual(self.post(snap).status_code, 403)
        with patch.dict('os.environ', {'GRAPHRAG_KM_RERANKER_MODEL': str(self.root / 'missing-model')}):
            self.assertIsNone(self.search().get('snapshot_id'))
            self.assertEqual(self.post(snap).status_code, 503)
        self.scorer.assert_not_called()

    def test_non_drive_colon_matches_km_relative_path_contract(self):
        path = 'section/heading: definition.md'
        body = 'Retrieval evidence 2'
        (self.root / 'section').mkdir()
        (self.root / path).write_text(body, encoding='utf-8')
        with closing(sqlite3.connect(self.db)) as writer, writer:
            writer.execute('INSERT INTO note_graph_state VALUES (?, ?)', (path, compute_content_hash(body, {})))
        new = search_server._load_runtime_state(self.db, self.root)
        self.addCleanup(new['conn'].close)
        search_server._replace_runtime_state(search_server.app, new)
        with patch.object(graph_search, 'hybrid_search', return_value=[{'source_note': path}]):
            data = self.search()
        self.assertEqual(data['results'][0]['source_note'], path)
        self.assertEqual(self.post(data.get('snapshot_id'), [data['results'][0]['note_id']]).status_code, 200)

    def test_structure_can_break_only_exact_cross_encoder_ties(self):
        def community_prefers_hub(results, *_):
            return sorted(results, key=lambda r: r['entity'] == 'hub', reverse=True)

        rows = [dict(self.rows[i], entity=name, centrality_score=1.0 if name == 'hub' else 0,
                     sparse_rank=2) for i, name in enumerate(('best', 'tied', 'hub', 'tail'))]
        ce = unittest.mock.Mock()
        ce.predict.return_value = [-1.01, -1.03, -1.03, -1.15]
        for mode in ('pure', 'capped'):
            with self.subTest(mode=mode), patch.object(graph_search, 'hybrid_search', return_value=rows), \
                 patch.object(graph_search, '_get_cross_encoder', return_value=ce), \
                 patch.object(graph_search, 'community_rescore', side_effect=community_prefers_hub), \
                 patch.dict('os.environ', {'GRAPHRAG_RERANK_MODE': mode, 'GRAPHRAG_RERANK_FUSION': '0'}):
                response = self.client.get('/api/search', params={'q': 'evidence', 'top_k': 4})
                self.assertEqual(response.status_code, 200)
                self.assertEqual([(r['entity'], r['rerank_score']) for r in response.json()['results']],
                                 [('best', -1.01), ('hub', -1.03), ('tied', -1.03), ('tail', -1.15)])
                shorter = self.client.get('/api/search', params={'q': 'evidence', 'top_k': 1})
                self.assertEqual(shorter.json()['results'][0]['entity'], 'best')
