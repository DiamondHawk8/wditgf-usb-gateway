from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
import tempfile
import unittest
from unittest.mock import patch

from gateway_runtime import telemetry
from head_stream import Reading
from heading_alignment import align_heading, load_offset, set_offset
from usb_gateway import main


class HeadingAlignmentTests(unittest.TestCase):
    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        settings = patch.dict('os.environ', {'LOCALAPPDATA': self.storage.name})
        settings.start()
        self.addCleanup(settings.stop)

    def run_cli(self, *options):
        output = StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['--device-id', 'demo-001', *options]), 0)
        return output.getvalue()

    def test_cli_persists_and_resets_only_the_selected_device(self):
        self.assertIn('+0 degrees', self.run_cli('--show-heading-offset'))
        self.assertIn('-12.5 degrees', self.run_cli('--set-heading-offset', '-12.5'))
        set_offset('Demo-001', 2.5)
        self.assertIn('-12.5 degrees', self.run_cli('--show-heading-offset'))
        self.assertIn('+0 degrees', self.run_cli('--reset-heading-offset'))
        self.assertEqual(load_offset('demo-001'), 0)
        self.assertEqual(load_offset('Demo-001'), 2.5)

    def test_invalid_offset_keeps_the_saved_value(self):
        self.run_cli('--set-heading-offset', '3')
        for invalid in ('181', 'nan', 'inf'):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as failure:
                main(['--set-heading-offset', invalid])
            self.assertEqual(failure.exception.code, 2)
            self.assertEqual(load_offset('demo-001'), 3)

    def test_positive_and_negative_offsets_wrap_at_north(self):
        self.assertEqual(align_heading(350, 12), 2)
        self.assertEqual(align_heading(5, -10), 355)
        self.assertEqual(align_heading(0, -1e-200), 0)

    def test_telemetry_applies_alignment_once_and_preserves_metadata_and_errors(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        for status, heading in (('ok', 350), ('uncalibrated', None), ('sensor_error', None)):
            reading = Reading(10, heading, status, status, 'level', 'fitted_unvalidated', 10, .2)
            original = telemetry('session', 7, reading, now, 10.1)
            aligned = telemetry('session', 7, reading, now, 10.1, heading_offset=12)
            self.assertEqual(aligned, {**original, 'heading_deg': 2 if status == 'ok' else None})


if __name__ == '__main__':
    unittest.main()
