import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

SCRIPT = Path(__file__).parent / "benchmark_bbox.py"
spec = importlib.util.spec_from_file_location("benchmark_bbox", SCRIPT)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class SummaryTests(unittest.TestCase):
    def test_summarize_geojson_page(self):
        row = benchmark.summarize(
            "small",
            "-1,2,3,4",
            0,
            200,
            12.3456,
            b'{"features":[{},{}],"next_cursor":"opaque"}',
        )
        self.assertEqual(row["feature_count"], 2)
        self.assertTrue(row["has_next_cursor"])
        self.assertEqual(row["status"], 200)
        self.assertEqual(row["duration_ms"], 12.346)
        self.assertEqual(row["response_bytes"], 43)

    def test_run_requests_public_features_page_with_all_parameters(self):
        class Response:
            status = 200

            def __init__(self, body):
                self.body = body

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        response_body = b'{"features":[{}],"next_cursor":null}'
        with patch.object(
            benchmark.urllib.request, "urlopen", return_value=Response(response_body)
        ) as urlopen:
            rows = benchmark.run(
                "http://localhost:8000/", "public layer", 2, 0.01, limit=20, precision=6
            )

        self.assertEqual(len(rows), 3)
        called_urls = [call.args[0] for call in urlopen.call_args_list]
        parsed = urlparse(called_urls[0])
        self.assertEqual(parsed.path, "/api/v1/layers/public%20layer/features")
        self.assertEqual(
            parse_qs(parsed.query),
            {
                "bbox": [benchmark.SCENARIOS["small"]],
                "limit": ["20"],
                "precision": ["6"],
                "simplify": ["0.01"],
            },
        )
        self.assertEqual(rows[0]["feature_count"], 1)
        self.assertFalse(rows[0]["has_next_cursor"])

    def test_invalid_json_does_not_invent_features(self):
        row = benchmark.summarize("world", "bbox", 0, 503, 1, b"unavailable")
        self.assertIsNone(row["feature_count"])
        self.assertIsNone(row["has_next_cursor"])


if __name__ == "__main__":
    unittest.main()
