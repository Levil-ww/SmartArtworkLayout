# -*- coding: utf-8 -*-
"""Test tifffile streaming writing from a tile generator."""
import os
import time
import numpy as np
import tifffile

W, H = 8504, 12000
TILE = 512


def tile_gen(mode):
    th = TILE
    tw = TILE
    for y in range(0, H, th):
        for x in range(0, W, tw):
            h = min(th, H - y)
            w = min(tw, W - x)
            arr = np.zeros((h, w, 3), dtype=np.uint8)
            arr[:, :, 0] = (x // 8) % 256
            arr[:, :, 1] = (y // 8) % 256
            arr[:, :, 2] = 200
            yield arr


for compression in (None, "zlib"):
    path = os.path.join(os.path.dirname(__file__), "test_stream_%s.tif" % compression)
    t0 = time.time()
    with tifffile.TiffWriter(path, bigtiff=False) as tif:
        tif.write(tile_gen(compression), shape=(H, W, 3), dtype=np.uint8,
                  tile=(TILE, TILE), compression=compression, photometric="rgb",
                  resolution=(150, 150), resolutionunit="INCH")
    dt = time.time() - t0
    size = os.path.getsize(path)
    print(compression, "write sec", round(dt, 1), "MB", round(size / 1e6, 1))
    with tifffile.TiffFile(path) as t:
        page = t.pages[0]
        print("  readback", page.shape, page.compression, page.tilewidth, page.tilelength)
    os.remove(path)
