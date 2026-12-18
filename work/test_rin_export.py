import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import tifffile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from app import exporter


class TestRinExport(unittest.TestCase):
    def test_strips_preserve_rgb_and_size(self):
        rgb = np.random.default_rng(42).integers(256, size=(731, 517, 3), dtype=np.uint8)

        def render(placements, start, stop, width, cache):
            return rgb[start:stop].copy()

        with tempfile.TemporaryDirectory() as directory, patch.object(exporter, "_render_band", render):
            for comp in ("lzw", "zlib", None):
                with self.subTest(comp=comp):
                    path, _ = exporter._write_tiff(
                        Path(directory) / "sample", SimpleNamespace(placements=[]),
                        7, 731, 517, None, comp, "test", lambda rows: None, None, 1)
                    with tifffile.TiffFile(path) as tif:
                        page = tif.pages[0]
                        self.assertFalse(page.is_tiled)
                        self.assertEqual(page.rowsperstrip, 128)
                        self.assertEqual(page.predictor, 2 if comp == "lzw" else 1)
                        self.assertEqual(page.resolution, (150, 150))
                        self.assertEqual(page.resolutionunit, 2)
                        self.assertIn(34675, page.tags)
                        np.testing.assert_array_equal(page.asarray(), rgb[7:])


if __name__ == "__main__":
    unittest.main()
