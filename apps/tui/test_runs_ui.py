import os
import unittest
import ntkanban as k
import runs_ui


_SAVED_ENV = {}


def setUpModule():
    """A TASKHUB_* variable in the shell must not leak into the tests."""
    for name in [n for n in os.environ if n.startswith("TASKHUB_")]:
        _SAVED_ENV[name] = os.environ.pop(name)


def tearDownModule():
    os.environ.update(_SAVED_ENV)


class RunsUiTest(unittest.TestCase):
    def setUp(self):
        self.runs = [
            {"id": "01M7HB00000000000000RSHEK2", "task_id": "t1", "state": "review", "runner": "runner-a", "agent": "builder", "model": "sonnet", "worker": "box", "branch": "impl/1-a", "epoch": 1},
            {"id": "01M7HB00000000000000DTASRT", "task_id": "t1", "state": "failed", "runner": "runner-a", "agent": "builder", "model": "sonnet", "worker": "box", "branch": "impl/1-a", "epoch": 1, "reason": "401"},
            {"id": "01M7HB00000000000000Q7P4L9", "task_id": "t2", "state": "needs-input", "runner": "runner-b", "agent": "crew-builder", "model": "sonnet", "worker": "box", "branch": "impl/2-b", "epoch": 1},
        ]
        self.tasks = {
            "t1": {"id": "t1", "code": "#004", "title": "Retro snake"},
            "t2": {"id": "t2", "code": "#003", "title": "Section colors"},
        }

    def test_filter_and_latest(self):
        self.assertEqual(runs_ui.latest_run(self.runs, "t1")["id"], self.runs[0]["id"])
        self.assertEqual(len(runs_ui.filter_runs(self.runs, "task", "t1")), 2)
        self.assertEqual(len(runs_ui.filter_runs(self.runs, "review")), 1)
        self.assertEqual(len(runs_ui.filter_runs(self.runs, "needs-input")), 1)

    def test_render_runs_screen_and_modal(self):
        out = runs_ui.render_runs_screen(self.runs, self.tasks, 0, "task", "t1", {}, "", (110, 30))
        self.assertIn("RSHEK2", out)
        self.assertIn("Retro snake", out)
        self.assertIn("accept", out)

        box, bw = runs_ui.render_modal({"kind": "delegate", "task": self.tasks["t1"], "runner_idx": 0, "model_idx": 0}, 100, 30)
        self.assertGreater(bw, 40)
        self.assertTrue(any("Delegate" in ln for ln in box))

    def test_header_and_card_run_badge(self):
        hdr, spots = k.header(2, "all", "section", 1000.0, "", 120, runs=self.runs)
        self.assertTrue(any(sp[2:] == ("view", "runs") for sp in spots))
        self.assertIn("1 rev", hdr)
        lines = k.card({"id": "t1", "code": "#004", "title": "Snake", "prio": "High", "section": "Working", "profile": "work", "size": "1h", "due": "", "deck": False, "next": ""}, 40, False, k.date(2026, 11, 16), run=self.runs[0])
        self.assertIn("RSHEK2", lines[1])


if __name__ == "__main__":
    unittest.main()
