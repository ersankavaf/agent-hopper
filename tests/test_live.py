from __future__ import annotations

import io
import threading
import unittest

from agent_hopper import live
from agent_hopper.quota import FIVE_HOUR, QuotaReport, QuotaWindow


def good(provider, used):
    return QuotaReport(provider, windows=[QuotaWindow(FIVE_HOUR, "5h", used)])


class ReadingsTests(unittest.TestCase):
    def test_a_failed_read_keeps_the_last_good_one(self):
        state = live.Readings()
        state.update([good("codex", 0.4), good("claude", 0.1)], now=100.0)
        state.update([QuotaReport("codex", error="app-server timed out"), good("claude", 0.2)], now=160.0)
        by_name = {r.provider: r for r in state.reports}
        self.assertEqual(by_name["codex"].windows[0].used, 0.4)  # kept
        self.assertEqual(by_name["claude"].windows[0].used, 0.2)  # updated
        self.assertEqual(state.failed["codex"], ("app-server timed out", 100.0))
        state.update([good("codex", 0.5), good("claude", 0.2)], now=220.0)
        self.assertEqual(state.failed, {})

    def test_footer_counts_down_to_the_next_read(self):
        state = live.Readings(read_at=1000.0)
        text = "\n".join(live.footer(state, 60, 1015.0, io.StringIO()))
        self.assertIn("(15s ago)", text)
        self.assertIn("next read in 45s", text)
        self.assertIn("Ctrl-C to quit", text)


class WatchTests(unittest.TestCase):
    def test_reads_again_and_redraws_until_stopped(self):
        out, stop = io.StringIO(), threading.Event()
        reads = []

        def read():
            reads.append(1)
            if len(reads) >= 2:
                stop.set()
            return [good("codex", 0.25 * len(reads))]

        def render(reports):
            return f"codex used {reports[0].windows[0].used:.2f}"

        thread = threading.Thread(target=live.watch, args=(read, render),
                                  kwargs=dict(interval=0.05, out=out, redraw=0.01, stop=stop))
        thread.start()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        text = out.getvalue()
        self.assertTrue(text.startswith(live.ENTER))  # alternate screen
        self.assertTrue(text.endswith(live.LEAVE))  # and the terminal given back
        self.assertIn("codex used 0.25", text)
        self.assertGreaterEqual(len(reads), 2)


if __name__ == "__main__":
    unittest.main()
