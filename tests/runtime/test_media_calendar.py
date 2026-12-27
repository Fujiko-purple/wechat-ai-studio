"""Background plaintext intake operates on synthetic local archives only."""

import time
import unittest
from threading import Event
from unittest.mock import patch

import test_media_intake as fixtures
from wxbot_studio.core import events
from wxbot_studio.runtime.media_calendar import Calendar


class MediaCalendar(unittest.TestCase):
    setUp = fixtures.Intake.setUp
    enable = fixtures.Intake.enable
    manifest = fixtures.Intake.manifest

    def test_only_enabled_authorized_archive_receives_late_files(self):
        self.enable(False)
        self.manifest()
        calendar = Calendar(self.cfg, events.RuntimeLog(self.cfg))
        self.assertEqual(calendar.tick(), 0)
        self.enable(True)
        with patch("wxbot_studio.runtime.media_intake.time.time", return_value=100):
            self.assertEqual(calendar.tick(), 1)
        self.assertFalse(self.w.execute("SELECT 1 FROM media_assets").fetchone())
        (self.root / "photo.png").write_bytes(self.data)
        with patch("wxbot_studio.runtime.media_intake.time.time", return_value=106):
            self.assertEqual(calendar.tick(), 1)
        self.assertEqual(self.w.execute("SELECT count(*) FROM media_message_refs").fetchone()[0], 1)
        self.w.execute("UPDATE account_groups SET state='inactive' WHERE account_scope_id=?", (self.owner,))
        self.assertEqual(calendar.tick(), 0)

    def test_failure_does_not_kill_loop_and_repeated_warning_is_deduplicated(self):
        log = events.RuntimeLog(self.cfg)
        calendar = Calendar(self.cfg, log)
        calls = []

        def cycle():
            calls.append(1)
            if len(calls) <= 2:
                raise OSError("private path must not be logged")
            calendar.stop.set()
            return 0

        with patch.object(calendar, "tick", side_effect=cycle), patch.object(calendar.stop, "wait", return_value=False):
            calendar._run()
        self.assertEqual(len(calls), 3)
        rows = log.read()["items"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("private path", str(rows))

    def test_start_is_idempotent_and_close_interrupts_idle_wait(self):
        calendar = Calendar(self.cfg, events.RuntimeLog(self.cfg))
        calendar.interval = 300
        ready = Event()
        with patch.object(calendar, "tick", side_effect=lambda: ready.set()):
            try:
                calendar.start()
                original = calendar.thread
                calendar.start()
                self.assertIs(original, calendar.thread)
                self.assertTrue(ready.wait(2))
                started = time.monotonic()
                calendar.close()
                self.assertLess(time.monotonic() - started, 1)
                self.assertFalse(calendar.thread.is_alive())
            finally:
                calendar.close()


if __name__ == "__main__":
    unittest.main()
