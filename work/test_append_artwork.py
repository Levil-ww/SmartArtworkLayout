"""运行 python work/test_append_artwork.py 验证选目录预览和追加后重排。"""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from PyQt5.QtWidgets import QApplication, QTreeView, QDialogButtonBox
from PyQt5.QtTest import QTest
from PyQt5.QtCore import Qt
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app.ui import MainWindow, BatchFolderDialog, QFileDialog, ArtworkQuantityDialog, QInputDialog
from app.packer import build_layout

def test_append_artwork():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        batch = root / 'batch'
        batch.mkdir()
        a, b, c = (batch / 'a.JPG', batch / 'b.png', root / 'a.JPG')
        for p in (a, b, c):
            Image.new('RGB', (300, 500)).save(p, dpi=(150, 150))
        d = BatchFolderDialog(None, str(batch))
        d.setViewMode(QFileDialog.Detail)
        d.show()
        for _ in range(100):
            QTest.qWait(30)
            view = d.findChild(QTreeView)
            if view.model().rowCount(view.rootIndex()) == 2:
                break
        assert view.model().rowCount(view.rootIndex()) == 2
        tree = view
        idx = tree.model().index(0, 0, tree.rootIndex())
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, pos=tree.visualRect(idx).center())
        QTest.qWait(100)
        assert d.preview.pixmap() and Path(d.selectedFiles()[0]) == batch
        assert d.findChild(QDialogButtonBox).buttons()[0].isEnabled()
        d.accept()
        assert d.result() and Path(d.selectedFiles()[0]) == batch
        d.close()
        w = MainWindow()
        w._remember_selection_dir = lambda *args: None
        w.load_folder(str(batch))

        def pack():
            result = build_layout(w.scan_result, 160, 300, 0.3, budget_sec=0.1, use_patterns=False, deep_lns=False)
            print('packed', result.packed_count)
            assert result.packed_count == len(w.scan_result.items)
            return result
        w.layout_result = old = pack()

        def pick(*files, quantities=(1,), accepted=True):
            def confirm(dialog):
                assert dialog.quantities == [1] * len(quantities)
                for spin, qty in zip(dialog._spins, quantities):
                    spin.setValue(qty)
                return int(accepted)

            with patch.object(QFileDialog, 'getOpenFileNames', return_value=([str(p) for p in files], '')), \
                    patch.object(ArtworkQuantityDialog, 'exec_', confirm):
                w.choose_files()
        pick()
        pick(a)
        pick(c, accepted=False)
        assert w.layout_result is old
        pick(a, c)
        assert w.layout_result is None and [i.index for i in w.scan_result.items] == [1, 2, 3]
        assert w.scan_result.folder == batch
        w.layout_result = old = pack()

        def edit(row, qty, accepted=True):
            with patch.object(QInputDialog, 'getInt', return_value=(qty, accepted)):
                w.art_table.cellDoubleClicked.emit(row, 4)

        edit(2, 5, False)
        edit(2, 1)
        assert w.layout_result is old
        edit(2, 5)
        assert w.layout_result is None and w.art_table.item(2, 4).text() == '5'
        assert w.art_table.rowCount() == 3
        result = pack()
        assert result.packed_count == 7
        result.rolls[0].placements = [p for p in result.rolls[0].placements if p.item.index != 7]
        w._populate_art_table(result)
        assert '4/5' in w.art_table.item(2, 5).text()
        assert '已排 6 · 未排 1' in w.lbl_list_summary.text()
        edit(2, 2)
        assert len(w.scan_result.items) == 4
        pack()
        w.load_folder(str(batch))
        assert len(w.scan_result.items) == 2
        pick(c, quantities=(5,))
        edit(0, 3)
        assert len({i.index for i in w.scan_result.items}) == 9
        assert w.art_table.item(0, 4).text() == '3'
        pack()
        w = MainWindow()
        w._remember_selection_dir = lambda *args: None
        pick(a, b, quantities=(5, 3))
        assert len(w.scan_result.items) == 8
        pack()
        print('OK')
if __name__ == '__main__':
    test_append_artwork()
