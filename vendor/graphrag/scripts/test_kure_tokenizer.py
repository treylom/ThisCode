"""KURE-Reranker-nano special tokens and README scores through the one CrossEncoder loader (KM 2.0.2).

Real model, CPU, offline. Skipped when the weights are not in the local Hugging Face cache.
transformers 5.6.2 builds KURE's pair template as [CLS]=5 … [SEP]=3; the model ships <s>=0 … </s>=1.
"""
import os
import unittest

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")

import graph_search

QUERY = "대한민국의 수도는 어디인가요?"
DOCS = ["대한민국의 수도는 서울입니다.", "The capital of South Korea is Seoul.", "바나나는 열대 지역에서 재배되는 과일입니다."]


def cached(repo):
    """Local snapshot folder of a hub model (some caches have no refs/main, so look at snapshots/ directly)."""
    import glob
    root = os.path.expanduser("~/.cache/huggingface/hub/models--" + repo.replace("/", "--") + "/snapshots/*/")
    hits = sorted(p for p in glob.glob(root) if os.path.isfile(os.path.join(p, "tokenizer.json")))
    return hits[0].rstrip("/") if hits else None


@unittest.skipUnless(cached("nlpai-lab/KURE-Reranker-nano"), "KURE weights not cached")
class KureTokenizerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from torch.nn import Identity
        cls.identity = Identity
        cls.path = cached("nlpai-lab/KURE-Reranker-nano")
        cls.encoder = graph_search._load_cross_encoder(cls.path, local_files_only=True, device="cpu")

    def test_pair_starts_with_bos_0_and_ends_with_eos_1(self):
        ids = self.encoder.tokenizer(QUERY, DOCS[0])["input_ids"]
        self.assertEqual((ids[0], ids[-1]), (0, 1))

    def test_readme_pair_positive_unrelated_negative(self):
        scores = self.encoder.predict([(QUERY, d) for d in DOCS], activation_fn=self.identity()).tolist()
        self.assertGreater(scores[0], 0)
        self.assertGreater(scores[1], 0)
        self.assertLess(scores[2], 0)
        # independent reproduction [+6.3864, +1.9001, -11.8516] (CPU)
        for got, want in zip(scores, (6.3864, 1.9001, -11.8516)):
            self.assertAlmostEqual(got, want, places=3)

    def test_plain_load_is_the_bug_this_guards(self):
        from sentence_transformers import CrossEncoder
        plain = CrossEncoder(self.path, local_files_only=True, device="cpu")
        if plain.tokenizer(QUERY, DOCS[0])["input_ids"][0] == 0:
            self.skipTest("this transformers build already keeps the shipped template")
        self.assertTrue(graph_search._restore_post_processor(plain, self.path))
        self.assertEqual(plain.tokenizer(QUERY, DOCS[0])["input_ids"][0], 0)


@unittest.skipUnless(cached("nlpai-lab/KURE-Reranker-nano"), "KURE weights not cached")
class KureFingerprintTest(unittest.TestCase):
    """Same fingerprint as the benchmark reranker: restored = d81e3018b0e8a9e1."""

    def setUp(self):
        from unittest.mock import patch
        self.path = cached("nlpai-lab/KURE-Reranker-nano")
        self.enterContext(patch.object(graph_search, "kure_model_path", return_value=self.path))
        self.enterContext(patch.dict(graph_search._TOKENIZER_STATUS, clear=True))

    def test_restored_tokenizer_matches_the_bench_fingerprint(self):
        status = graph_search.kure_tokenizer_status()
        self.assertEqual((status["tok_probe"], status["tok_probe_expect"], status["ok"], status["state"]),
                         ("d81e3018b0e8a9e1", "d81e3018b0e8a9e1", True, "match"))

    def test_without_the_restore_kure_is_switched_off_not_the_process(self):
        from unittest.mock import patch
        with patch.object(graph_search, "_restore_post_processor", return_value=False):
            status = graph_search.kure_tokenizer_status()
            self.assertEqual((status["tok_probe"], status["ok"]), ("9494ddec67cc8ccf", False))  # transformers 5.6.2 plain
            with self.assertRaises(graph_search.KureTokenizerMismatch):
                graph_search._load_cross_encoder(self.path, local_files_only=True, device="cpu")
            with self.assertRaises(ImportError):  # callers' existing "no reranker" path
                graph_search.predict_kure_logits(QUERY, DOCS)

    def test_kure_under_an_alias_path_is_still_checked(self):
        # The KURE role decides, not the folder name.
        import tempfile
        from unittest.mock import patch
        alias = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "kure")
        os.mkdir(alias)
        for name in os.listdir(self.path):
            os.symlink(os.path.join(self.path, name), os.path.join(alias, name))
        self.assertIsNone(graph_search._probe_expect(alias))
        with patch.object(graph_search, "kure_model_path", return_value=alias):
            self.assertEqual(graph_search.kure_tokenizer_status()["state"], "match")
            graph_search._TOKENIZER_STATUS.clear()
            with patch.object(graph_search, "_restore_post_processor", return_value=False):
                self.assertEqual(graph_search.kure_tokenizer_status()["state"], "mismatch")
                with self.assertRaises(graph_search.KureTokenizerMismatch):
                    graph_search._load_cross_encoder(alias, kure=True, local_files_only=True, device="cpu")

    def test_models_outside_the_table_are_not_checked(self):
        self.assertIsNone(graph_search._probe_expect("BAAI/bge-reranker-base"))
        self.assertEqual(graph_search._probe_expect(self.path), "d81e3018b0e8a9e1")


@unittest.skipUnless(cached("BAAI/bge-reranker-base"), "bge-reranker-base weights not cached")
class BgeUntouchedTest(unittest.TestCase):
    def test_bge_template_already_matches_and_scores_hold(self):
        from sentence_transformers import CrossEncoder
        from torch.nn import Identity
        path = cached("BAAI/bge-reranker-base")
        plain = CrossEncoder(path, local_files_only=True, device="cpu", activation_fn=Identity())
        self.assertFalse(graph_search._restore_post_processor(plain, path))  # nothing to restore
        self.assertIsNone(graph_search._probe_expect(path))  # not in the fingerprint table
        loaded = graph_search._load_cross_encoder(path, local_files_only=True, device="cpu", activation_fn=Identity())
        a = plain.predict([(QUERY, DOCS[0]), (QUERY, DOCS[2])]).tolist()
        b = loaded.predict([(QUERY, DOCS[0]), (QUERY, DOCS[2])]).tolist()
        self.assertEqual(a, b)
        # bge-reranker-base scores this Korean README pair below zero by itself ([-2.0686, +4.2934, -10.1936] on CPU);
        # Checked separately, the English and the unrelated pair: +4.2934 / -10.1936.
        c = loaded.predict([(QUERY, DOCS[1]), (QUERY, DOCS[2])]).tolist()
        self.assertAlmostEqual(c[0], 4.2934, places=3)
        self.assertAlmostEqual(c[1], -10.1936, places=3)


if __name__ == "__main__":
    unittest.main()
