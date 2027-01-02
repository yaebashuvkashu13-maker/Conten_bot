import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import mlbb_mode as mode
import metro_pipeline as pipeline


class DeliverySpeed(unittest.TestCase):
    def setUp(self):
        mode._banner_windows.clear()
        self.addCleanup(mode._banner_windows.clear)
        active = patch.object(mode.ready, "ACTIVE", True)
        active.start()
        self.addCleanup(active.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "game"
        self.path.write_bytes(b"one")
        self.pulse = Mock()

    def scan(self, start, span):
        return mode.banners(self.path, start, span, self.pulse)

    def test_overlap_preserves_context_and_grid(self):
        def sample(path, offset, span, pulse):
            return [(offset + i / 2 + .25, 3) for i in range(int(span*2))]
        with patch.object(mode, "_scan_banners", side_effect=sample) as scan:
            self.scan(0, 165)
            scan.reset_mock()
            self.assertEqual(self.scan(70, 215), sample(None, 70, 215, None))
            self.assertEqual(sum(call.args[2] for call in scan.call_args_list), 120)
            scan.reset_mock()
            self.scan(70, 215)
            scan.assert_not_called()

    def test_negative_cache_and_replacement(self):
        with patch.object(mode, "_scan_banners", return_value=[]) as scan:
            self.scan(0, 20)
            self.scan(0, 20)
            self.assertEqual(scan.call_count, 1)
            self.path.write_bytes(b"other")
            self.scan(0, 20)
            self.scan(.25, 20)
            self.assertEqual(scan.call_count, 3)

    def test_failed_window_retries(self):
        with patch.object(mode, "_scan_banners", side_effect=[[], ValueError(), [], []]) as scan:
            with self.assertRaises(ValueError):
                self.scan(0, 60)
            self.scan(0, 60)
            self.assertEqual(scan.call_count, 4)

    def test_pacing(self):
        with (patch.object(pipeline, "MLBB", True),
              patch.object(pipeline, "mlbb_mode", mode, create=True),
              patch.dict(os.environ, OWNER_ID="1", VIDEO_DELIVERY_PAUSED="0"),
              patch.object(mode.ready, "deliver", side_effect=[True, True, False]),
              patch.object(pipeline.time, "monotonic", side_effect=[0, .8, 1, 3, 4, 5])):
            for expected in (.2, 0, 1):
                self.assertAlmostEqual(pipeline.delivery_cycle(None, None)[0], expected)
            os.environ["VIDEO_DELIVERY_PAUSED"] = "1"
            self.assertEqual(pipeline.delivery_cycle(None, None)[0], 15)
