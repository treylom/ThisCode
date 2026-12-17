"""graph_search._predict_fixed_shapes — few fixed input shapes on MPS, same scores in the caller's order (KM 2.0.2)."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import graph_search


class FakeEncoder:
    """Scores a pair by the number in its document; records every (rows, padded length) shape it is given."""

    def __init__(self, device="mps"):
        self.device = SimpleNamespace(type=device)
        self.module = SimpleNamespace(processing_kwargs={"text": {"truncation": "longest_first"}})
        self.max_seq_length = 8192
        self.shapes = []
        self.tokenizer = lambda q, d, **kw: {"input_ids": [0] * min(len(q.split()) + len(d.split()), kw["max_length"])}

    def __getitem__(self, i):
        return self.module

    def predict(self, rows, batch_size=32, **kwargs):
        text = self.module.processing_kwargs.get("text", {})
        self.shapes.append((len(rows), text.get("max_length"), text.get("padding")))
        return np.array([float(d.split()[0]) for _, d in rows])


def pairs(lengths):
    return [("q", " ".join([str(i)] + ["w"] * (n - 2))) for i, n in enumerate(lengths)]


class FixedShapesTest(unittest.TestCase):
    def test_mps_scores_keep_order_and_use_one_shape_per_bucket(self):
        enc = FakeEncoder()
        lengths = [900, 40, 300, 129, 2000, 60, 1100, 127, 128, 700] * 8  # 80 pairs, five buckets
        out = graph_search._predict_fixed_shapes(enc, pairs(lengths))
        self.assertEqual(list(out), [float(i) for i in range(len(lengths))])
        shapes = {(rows, length) for rows, length, _ in enc.shapes}
        self.assertEqual(shapes, {(32, 128), (16, 256), (8, 512), (4, 1024), (2, 2048)})
        self.assertTrue(all(pad == "max_length" for _, _, pad in enc.shapes))
        self.assertEqual(enc.module.processing_kwargs, {"text": {"truncation": "longest_first"}})  # restored

    def test_same_shapes_whatever_the_request_size(self):
        enc = FakeEncoder()
        for n in (1, 5, 50, 75, 100):
            graph_search._predict_fixed_shapes(enc, pairs([200] * n))
        self.assertEqual({(rows, length) for rows, length, _ in enc.shapes}, {(16, 256)})

    def test_longest_bucket_still_runs_one_row(self):
        # bucket 8192 (model maximum): 4096 // 8192 = 0 -> the batch must stay at least 1.
        enc = FakeEncoder()
        out = graph_search._predict_fixed_shapes(enc, pairs([8100, 50, 8192]))
        self.assertEqual(list(out), [0.0, 1.0, 2.0])
        self.assertEqual(sorted({(rows, length) for rows, length, _ in enc.shapes}), [(1, 8192), (32, 128)])
        self.assertEqual(sum(rows for rows, length, _ in enc.shapes if length == 8192), 2)  # one call per long pair

    def test_old_sentence_transformers_without_module_list_falls_back_to_plain_predict(self):
        # sentence-transformers < 5 has no encoder[0].processing_kwargs —
        # the MPS path must not raise; it scores with the plain predict (shapes not fixed) instead.
        class OldEncoder:
            device = SimpleNamespace(type="mps")
            max_seq_length = 512
            tokenizer = staticmethod(lambda q, d, **kw: {"input_ids": [0, 1]})

            def __init__(self):
                self.calls = []

            def predict(self, rows, **kwargs):
                self.calls.append(len(rows))
                return np.array([float(d.split()[0]) for _, d in rows])

        enc = OldEncoder()
        out = graph_search._predict_fixed_shapes(enc, pairs([40, 300, 60]))
        self.assertEqual(list(out), [0.0, 1.0, 2.0])
        self.assertEqual(enc.calls, [3])  # one plain call, no padding rows

    def test_settings_are_restored_when_predict_fails(self):
        enc = FakeEncoder()

        def boom(rows, batch_size=32, **kwargs):
            raise RuntimeError("mps out of memory")
        enc.predict = boom
        with self.assertRaises(RuntimeError):
            graph_search._predict_fixed_shapes(enc, pairs([300, 40]))
        self.assertEqual(enc.module.processing_kwargs, {"text": {"truncation": "longest_first"}})
        self.assertFalse(graph_search._predict_lock.locked())

    def test_cpu_and_switch_off_use_the_library_default(self):
        for device, env in (("cpu", "auto"), ("mps", "0")):
            enc = FakeEncoder(device)
            with patch.dict(os.environ, {"GRAPHRAG_RERANK_FIXED_SHAPES": env}):
                out = graph_search._predict_fixed_shapes(enc, pairs([300, 40, 900]))
            self.assertEqual(list(out), [0.0, 1.0, 2.0])
            self.assertEqual(enc.shapes, [(3, None, None)])


if __name__ == "__main__":
    unittest.main()
