# Why this file exists: the 2026-12-06 `snake_03122026` run's operator pressed Ctrl-C five times
# during the design phase and got "finishing this feature, then stopping" five times while the run
# continued for fourteen more minutes. The design and architecture phases run before the factory
# attaches its autopilot, so `request_stop` had nowhere to deliver the request — and the screen
# promised a stop that had not been scheduled anywhere (AGENTS rule 16: the run may not lie about
# what it is doing). These tests hold the three halves of the fix: the stop file is the durable
# door before the autopilot exists, a second press is the hard stop in both worlds, and only a
# file this process wrote is removed at close.
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from gamebuilder.autodiscovery import make_stop_handling
from gamebuilder.config import load_config


class _Feed:
    def __init__(self):
        self.messages: list[str] = []

    def stopped(self, msg: str) -> None:
        self.messages.append(msg)


class _Autopilot:
    def __init__(self):
        self.abort = threading.Event()
        self.stops: list[str] = []

    def stop(self, why: str = "requested") -> None:
        self.stops.append(why)
        self.abort.set()


class _GF:
    def __init__(self, autopilot=None):
        self.autopilot = autopilot


class StopBeforeAutopilotTests(unittest.TestCase):
    """The phase the live run died in: a stop requested before `gf.autopilot` exists."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-stop-"))
        self.cfg = load_config(workspace=self.tmp)
        self.feed = _Feed()
        self.gf = _GF(autopilot=None)                      # the design phase's shape
        self.state, self.request_stop, self.on_sigint, self.clear = make_stop_handling(
            get_gf=lambda: self.gf, feed=self.feed, cfg=self.cfg, ws=self.tmp)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _stop_file(self) -> Path:
        return self.tmp / self.cfg.autopilot.stop_file

    def test_the_request_lands_on_the_durable_door_instead_of_nowhere(self):
        self.on_sigint(2, None)                           # the first press, as the terminal delivers it
        self.assertTrue(self._stop_file().is_file(),
                        "the stop was promised but nothing was scheduled to hear it")
        self.assertEqual(self.state["why"], "interrupted")
        self.assertTrue(self.state["file"], "the run must know it wrote the file itself")
        self.assertIn("next seam", " ".join(self.feed.messages),
                      "the message must say where the stop will be heard, not where it will not")

    def test_the_second_press_is_the_hard_stop_the_first_one_offered(self):
        self.request_stop("interrupted")
        with self.assertRaises(SystemExit) as cm:
            self.on_sigint(2, None)
        self.assertEqual(cm.exception.code, 130,
                         "before the autopilot exists there is no abort event to check — the "
                         "record itself is the evidence, and 'Ctrl-C again to quit now' has to "
                         "mean it")
        self.assertIn("hard stop", " ".join(self.feed.messages))

    def test_the_first_press_alone_is_not_a_hard_stop(self):
        self.on_sigint(2, None)                            # one press: soft, recorded
        self.assertEqual(self.state["why"], "interrupted")
        self.assertTrue(self._stop_file().is_file())
        self.assertNotIn("hard stop", " ".join(self.feed.messages))

    def test_clear_removes_only_the_file_this_process_wrote(self):
        self.request_stop("interrupted")
        self.assertTrue(self._stop_file().is_file())
        self.clear()
        self.assertFalse(self._stop_file().is_file(),
                         "a stop written on the operator's behalf must not outlive the run")
        # …and an operator's own AUTOSTOP (this process did not write it) is never eaten.
        self._stop_file().write_text("operator's own\n", encoding="utf-8")
        self.state["file"] = False
        self.clear()
        self.assertTrue(self._stop_file().is_file(),
                        "the run ate an operator's stop file — the next run would inherit it")


class StopWithAutopilotTests(unittest.TestCase):
    """The attached world: the event is set, the file is not written, and the old contract holds."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gb-stop-"))
        self.cfg = load_config(workspace=self.tmp)
        self.feed = _Feed()
        self.ap = _Autopilot()
        self.gf = _GF(autopilot=self.ap)
        self.state, self.request_stop, self.on_sigint, self.clear = make_stop_handling(
            get_gf=lambda: self.gf, feed=self.feed, cfg=self.cfg, ws=self.tmp)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_the_event_is_set_and_no_file_is_written(self):
        self.on_sigint(2, None)                           # the first press, as the terminal delivers it
        self.assertTrue(self.ap.abort.is_set())
        self.assertEqual(self.ap.stops, ["interrupted"])
        self.assertFalse((self.tmp / self.cfg.autopilot.stop_file).exists(),
                         "with the autopilot attached the event is the door; a file would be a "
                         "second voice for one fact")
        self.assertIn("finishing this feature", " ".join(self.feed.messages))

    def test_the_second_press_after_abort_is_the_hard_stop(self):
        self.request_stop("interrupted")
        with self.assertRaises(SystemExit) as cm:
            self.on_sigint(2, None)
        self.assertEqual(cm.exception.code, 130)

    def test_clear_is_a_nothing_when_no_file_was_written(self):
        self.request_stop("interrupted")
        self.clear()                                      # must not raise, must not touch anything
        self.assertTrue(self.ap.abort.is_set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
