import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
from unittest import mock

from test_scan import Base
import reminder as r

MON, TUE, FRI = dt.date(2026, 12, 21), dt.date(2026, 12, 22), dt.date(2026, 12, 25)


class Reminder(Base):
    def setUp(self):
        super().setUp()
        self.cfg = {"state_dir": self.root / "state",
                    "cadence": {"every_weeks": 3, "weekday": "Monday", "time": "10:00"}}
        self.launch = mock.Mock()

    def go(self, today, answer, **kw):
        self.dialog = mock.Mock(return_value=answer)
        return r.check(self.cfg, today, self.dialog, self.launch, **kw)

    def test_silent_before_due_date(self):
        r.write_due(self.cfg, TUE)
        self.assertEqual(self.go(MON, "run"), "not due")
        self.dialog.assert_not_called()
        self.launch.assert_not_called()

    def test_run_and_skip_stay_on_monday_after_a_tuesday_snooze(self):
        for answer, launches in (("run", 1), ("skip", 0)):
            self.launch.reset_mock()
            r.write_due(self.cfg, MON)
            self.go(MON, "snooze")
            self.assertEqual(r.read_due(self.cfg), TUE)
            self.go(TUE, answer)
            self.assertEqual(r.read_due(self.cfg), dt.date(2027, 1, 11))
            self.assertEqual(self.launch.call_count, launches)

    def test_friday_snooze_is_monday(self):
        self.assertEqual((r.snooze_label(FRI), r.snooze_label(MON)), ("Monday", "Tomorrow"))
        self.go(FRI, "snooze")
        self.assertEqual(r.read_due(self.cfg), dt.date(2026, 12, 28))

    def test_timeout_and_missed_days(self):
        r.write_due(self.cfg, MON)
        self.go(MON, "timeout")
        self.assertEqual(r.read_due(self.cfg), MON)
        self.assertEqual(self.go(FRI, "timeout"), "timeout")
        self.dialog.assert_called_once()

    def test_failed_launch_keeps_due_date(self):
        r.write_due(self.cfg, MON)
        self.launch.side_effect = OSError("no terminal")
        with self.assertRaises(OSError):
            self.go(MON, "run")
        self.assertEqual(r.read_due(self.cfg), MON)

    def test_auto_open_skips_dialog_but_respects_due(self):
        r.write_due(self.cfg, TUE)
        self.assertEqual(self.go(MON, "x", auto_open=True), "not due")
        self.go(TUE, "x", auto_open=True)
        self.dialog.assert_not_called()
        self.launch.assert_called_once()

    def test_unreadable_state_is_an_error(self):
        r.write_due(self.cfg, MON)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(r.StateError):
                self.go(MON, "run")
        r.state_file(self.cfg).write_text("garbage")
        with self.assertRaises(r.StateError):
            self.go(MON, "run")
        self.dialog.assert_not_called()

    def test_command_line(self):
        cfg = self.root / "cfg.json"
        cfg.write_text(json.dumps({"state_dir": str(self.root / "state"), "cadence": self.cfg["cadence"]}))

        def run(*args):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                return r.main([*args, "--config", str(cfg)]), out.getvalue()
        self.assertIn("never set", run("--status")[1])
        self.assertEqual(run("--set-next", "2027-02-01")[0], 0)
        self.assertIn("2027-02-01", run("--status")[1])
        with mock.patch.object(r, "show_dialog", return_value="skip"):
            run("--preview")
        self.assertEqual(r.read_due(self.cfg), dt.date(2027, 2, 1))
        run("--reset")
        self.assertEqual(r.read_due(self.cfg), r.next_cycle(dt.date.today(), self.cfg))
        r.state_file(self.cfg).write_text("garbage")
        with mock.patch.dict(os.environ, {"INBOX_SWEEP_NO_POPUP": "1"}):
            self.assertEqual(run()[0], 2)
