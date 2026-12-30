"""benchmarks/published.py: the comparison, on made-up results (no network)."""

import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock

PATH = Path(__file__).resolve().parent.parent / "benchmarks" / "published.py"
spec = importlib.util.spec_from_file_location("benchmark_published", PATH)
published = importlib.util.module_from_spec(spec)
spec.loader.exec_module(published)


class CompareTest(unittest.TestCase):
    def test_partner_against_a_second_try(self):
        lead = published.group([("a", 0, 1), ("a", 1, 0), ("b", 0, 0), ("b", 1, 0), ("only-lead", 0, 1)])
        partner = published.group([("a", 0, 0), ("b", 0, 1), ("b", 1, None)])
        res = published.compare(lead, partner)
        self.assertEqual(res["tasks"], 2)
        self.assertEqual(res["lead"], 0.25)
        self.assertEqual(res["partner"], 0.5)
        self.assertAlmostEqual(res["rescued_by_retry"], 1 / 3)
        self.assertAlmostEqual(res["rescued_by_partner"], 2 / 3)
        self.assertEqual(res["either_retry"], 0.5)
        self.assertEqual(res["either_partner"], 0.75)

    def test_no_result_is_not_zero(self):
        res = published.compare({"a": {0: True}}, {"a": {0: True}})
        self.assertIsNone(res["either_retry"])
        self.assertIn("| At least one of two lead runs | - |", published.report("x", "y", res))

    def test_clear_differences_both_ways(self):
        lead = published.group([("x", 1, 0), ("x", 2, 0), ("y", 1, 1), ("y", 2, 1), ("z", 1, 1), ("z", 2, 0)])
        partner = published.group([("x", 1, 1), ("x", 2, 1), ("y", 1, 0), ("y", 2, 0), ("z", 1, 1), ("z", 2, 1)])
        text = published.differences(lead, partner)
        self.assertIn("Partner clearly better on 1 tasks:\n- x: lead 0 of 2, partner 2 of 2", text)
        self.assertIn("Lead clearly better on 1 tasks:\n- y: lead 2 of 2, partner 0 of 2", text)
        self.assertNotIn("- z", text)

    def test_fetch_reads_the_published_table(self):
        table = (b"configuration,round,instance_id,passed\n"
                 b"m_high,1,a,1\nm_high,2,a,0\nm_high,1,b,\nn_high,1,a,0\n")
        answers = [io.BytesIO(b'{"sha": "abc"}'), io.BytesIO(table)]
        with mock.patch.object(published.urllib.request, "urlopen", side_effect=answers) as opened:
            revision, runs = published.fetch()
        self.assertEqual((revision, runs), ("abc", {"m_high": {"a": {1: True, 2: False}}, "n_high": {"a": {1: False}}}))
        self.assertIn("/resolve/abc/manifest.csv", opened.call_args.args[0])

    def test_unknown_model_is_refused(self):
        with mock.patch.object(published, "fetch", return_value=("abc", {"known": {}})), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            published.main(["--lead", "known", "--partner", "other"])
        self.assertIn("no published results for other", err.getvalue())


if __name__ == "__main__":
    unittest.main()
