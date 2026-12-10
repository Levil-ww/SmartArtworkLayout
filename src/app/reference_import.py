# -*- coding: utf-8 -*-
"""人工参考排布图 → 列骨架模板。

输入当前批次图稿和一张或多张参考排布图（按页序），用归一化互相关
（NCC）在参考图中定位每张图稿，再用 CP-SAT 做毫米级间距微调，最后
生成与 ``layout_templates`` 相同格式的模板。

参考图默认按整幅卷宽绘制：图宽对应 ``width_cm``，高度方向按
``page_cm`` 切页；多张图时每张图依次作为一页。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image, ImageOps

from .models import ScanResult, cm_to_units, units_to_cm

REF_WIDTH_PX = 425          # 匹配用的参考图宽度（约 0.34cm/px，精度与速度的折中）
_CONFIDENT = 0.9            # 置信阈值：达到后优先按面积落位
_PEAK_COUNT = 8             # 每张图每个旋转保留的候选峰数
_GAP_RELAX_CM = 0.35        # 落位时允许的测量误差（随后由 CP-SAT 修正）


class ReferenceImportError(RuntimeError):
    """参考图无法生成有效模板。"""


@dataclass
class TemplateImportResult:
    template: dict
    material_cm: float
    utilization: float
    page_count: int
    low_scores: List[Tuple[str, float]]
    elapsed_sec: float

    @property
    def matched(self) -> int:
        return len(self.template.get("items", []))


# ---------------- 参考图读取 ----------------

def _load_tiff_stream(path: Path, target_w: int) -> np.ndarray:
    """按条带流式降采样 TIFF，避免一次性展开超大图。"""
    import tifffile

    with tifffile.TiffFile(str(path)) as tf:
        page = tf.pages[0]
        if page.is_tiled:
            raise ValueError("tiled TIFF 不支持流式读取")
        width, height = int(page.imagewidth), int(page.imagelength)
        factor = max(1, int(round(width / float(target_w))))
        nw = width // factor
        if nw < 8 or factor <= 0:
            raise ValueError("参考图过窄")
        rows_out = height // factor
        out = np.empty((rows_out, nw), np.float32)
        carry = np.empty((0, nw), np.float32)
        filled = 0
        for data, _idx, _shape in page.segments(maxworkers=1):
            arr = np.asarray(data)
            if arr.ndim == 4:
                arr = arr[0]
            if arr.ndim == 3:
                # 与 PIL 的 'L' 转换保持一致（ITU-R 601-2 亮度）
                arr = (arr[..., 0] * 0.299 + arr[..., 1] * 0.587
                       + arr[..., 2] * 0.114)
            if arr.ndim != 2 or arr.shape[0] == 0:
                continue
            rows = arr.shape[0]
            arr = arr[:, :nw * factor].reshape(rows, nw, factor).mean(axis=2)
            carry = np.concatenate([carry, arr], axis=0) if carry.size else arr
            k = carry.shape[0] // factor
            if k:
                block = carry[:k * factor].reshape(k, factor, nw).mean(axis=1)
                out[filled:filled + k] = block
                filled += k
                carry = carry[k * factor:]
        return out[:filled] if filled < rows_out else out


def _load_reference(path: Path, target_w: int = REF_WIDTH_PX) -> np.ndarray:
    """读取参考图为灰度 float32；大 TIFF 走流式降采样。"""
    Image.MAX_IMAGE_PIXELS = None
    if path.suffix.lower() in (".tif", ".tiff"):
        try:
            return _load_tiff_stream(path, target_w)
        except Exception:
            pass
    with Image.open(str(path)) as im:
        im = ImageOps.exif_transpose(im).convert("L")
        scale = min(1.0, target_w / float(im.width))
        size = (max(1, int(round(im.width * scale))), max(1, int(round(im.height * scale))))
        im = im.resize(size, Image.BOX)
        return np.asarray(im, dtype=np.float32)


# ---------------- 归一化互相关 ----------------

class _Matcher:
    def __init__(self, ref: np.ndarray):
        if ref.ndim != 2 or ref.shape[0] < 4 or ref.shape[1] < 4:
            raise ReferenceImportError("参考图尺寸过小，无法识别排布。")
        self.ref = ref
        self.H, self.W = ref.shape
        mean = float(ref.mean())
        std = float(ref.std()) or 1.0
        self.norm = ((ref - mean) / std).astype(np.float32)
        H, W = self.H, self.W
        self.i1 = np.zeros((H + 1, W + 1), np.float64)
        self.i2 = np.zeros((H + 1, W + 1), np.float64)
        self.i1[1:, 1:] = self.norm.cumsum(0).cumsum(1)
        self.i2[1:, 1:] = (self.norm.astype(np.float64) ** 2).cumsum(0).cumsum(1)
        self.fft = np.fft.rfft2(self.norm)

    def _stats(self, h: int, w: int):
        i1, i2 = self.i1, self.i2
        s = i1[h:, w:] - i1[:-h, w:] - i1[h:, :-w] + i1[:-h, :-w]
        e = i2[h:, w:] - i2[:-h, w:] - i2[h:, :-w] + i2[:-h, :-w]
        return s, e

    def maps(self, gray: np.ndarray):
        """返回 [(角度, NCC 图, 宽px, 高px)]，覆盖 0/90/180/270。"""
        out = []
        for angle, arr in ((0, gray), (90, np.rot90(gray, 1)),
                           (180, np.rot90(gray, 2)), (270, np.rot90(gray, 3))):
            h, w = arr.shape
            if h > self.H or w > self.W:
                continue
            t = arr - arr.mean()
            norm = float(np.sqrt((t * t).sum()))
            if norm <= 1e-6:
                continue
            t = (t / norm).astype(np.float32)
            pad = np.zeros((self.H, self.W), np.float32)
            pad[:h, :w] = t
            corr = np.fft.irfft2(self.fft * np.conj(np.fft.rfft2(pad)),
                                 s=(self.H, self.W))[:self.H - h + 1, :self.W - w + 1]
            s, e = self._stats(h, w)
            den = np.sqrt(np.maximum(e - s * s / (h * w), (h * w) * 0.0025))
            out.append((angle, (corr / den).astype(np.float32), w, h))
        return out


def _peaks(ncc: np.ndarray, h: int, w: int, count: int = _PEAK_COUNT):
    """取若干个局部峰值，供冲突时改用次优位置。"""
    out = []
    radius = max(4, int(min(h, w) * 0.25))
    work = ncc.copy()
    for _ in range(count):
        idx = int(np.argmax(work))
        y, x = divmod(idx, work.shape[1])
        value = float(work[y, x])
        if value <= 0.1:
            break
        out.append((value, x, y))
        work[max(0, y - radius):y + radius + 1,
             max(0, x - radius):x + radius + 1] = -1.0
    return out


# ---------------- 落位与间距修正 ----------------

def _fits(rect, used, width_u, height_u, gap_u, relax_u) -> bool:
    x, y, w, h = rect
    if x < 0 or y < 0 or x + w > width_u or y + h > height_u:
        return False
    x2, y2 = x + w, y + h
    for ax, ay, aw, ah in used:
        if not (x2 + gap_u - relax_u <= ax or ax + aw + gap_u - relax_u <= x
                or y2 + gap_u - relax_u <= ay or ay + ah + gap_u - relax_u <= y):
            return False
    return True


def _repair_cpsat(ps: List[tuple], width_u: int, height_u: int, gap_u: int,
                  bound_u: int, deadline: float) -> Optional[List[tuple]]:
    """用 CP-SAT 把位置微调回「互不重叠且间距≥gap」；失败返回 None。"""
    from ortools.sat.python import cp_model

    if not ps:
        return []
    model = cp_model.CpModel()
    xs, ys, dxs, dys = [], [], [], []
    for idx, (_k, x, y, w, h, _rot) in enumerate(ps):
        lo = max(0, x - bound_u)
        hi = max(lo, min(width_u - w, x + bound_u))
        xv = model.NewIntVar(lo, hi, "x%d" % idx)
        lo_y = max(0, y - bound_u)
        hi_y = max(lo_y, min(height_u - h, y + bound_u))
        yv = model.NewIntVar(lo_y, hi_y, "y%d" % idx)
        model.AddHint(xv, x)
        model.AddHint(yv, y)
        dx = model.NewIntVar(0, 2 * bound_u, "dx%d" % idx)
        dy = model.NewIntVar(0, 2 * bound_u, "dy%d" % idx)
        model.AddAbsEquality(dx, xv - x)
        model.AddAbsEquality(dy, yv - y)
        xs.append(xv)
        ys.append(yv)
        dxs.append(dx)
        dys.append(dy)
    n = len(ps)
    for i in range(n):
        wi, hi = ps[i][3], ps[i][4]
        for j in range(i + 1, n):
            wj, hj = ps[j][3], ps[j][4]
            b = [model.NewBoolVar("b%d_%d_%d" % (i, j, t)) for t in range(4)]
            model.Add(xs[i] + wi + gap_u <= xs[j]).OnlyEnforceIf(b[0])
            model.Add(xs[j] + wj + gap_u <= xs[i]).OnlyEnforceIf(b[1])
            model.Add(ys[i] + hi + gap_u <= ys[j]).OnlyEnforceIf(b[2])
            model.Add(ys[j] + hj + gap_u <= ys[i]).OnlyEnforceIf(b[3])
            model.AddBoolOr(b)
    model.Minimize(sum(dxs) + sum(dys))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(3.0, deadline - time.monotonic())
    solver.parameters.num_search_workers = 4
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None
    return [(ps[i][0], solver.Value(xs[i]), solver.Value(ys[i]), ps[i][3], ps[i][4], ps[i][5])
            for i in range(n)]


# ---------------- 主流程 ----------------

def generate_template(scan: ScanResult, ref_paths: Sequence[Path],
                      width_cm: float, page_cm: float, gap_cm: float,
                      progress: Optional[Callable[[str], None]] = None,
                      stop_event: Optional[threading.Event] = None) -> TemplateImportResult:
    started = time.monotonic()

    def report(msg: str):
        if progress is not None:
            progress(msg)

    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise ReferenceImportError("已取消参考图识别。")

    items = [i for i in scan.items if not i.excluded]
    if not items:
        raise ReferenceImportError("当前批次没有可排图稿。")
    if not ref_paths:
        raise ReferenceImportError("请选择至少一张参考排布图。")

    report("正在读取参考排布图…")
    images = []
    for path in ref_paths:
        images.append(_load_reference(Path(path)))
        check_stop()

    # 每张参考图依次作为一页；单张图超过页长时按页长切分。
    page_arrays: List[np.ndarray] = []
    for img in images:
        scale = width_cm / float(img.shape[1])
        height_cm = img.shape[0] * scale
        if height_cm <= page_cm * 1.05:
            page_arrays.append(img)
            continue
        step = max(1, int(round(page_cm / scale)))
        for start in range(0, img.shape[0], step):
            part = img[start:start + step]
            if part.shape[0] >= 8:
                page_arrays.append(part)
    if not page_arrays:
        raise ReferenceImportError("参考图为空或尺寸过小。")

    matchers = [_Matcher(a) for a in page_arrays]
    scales = [width_cm / float(a.shape[1]) for a in page_arrays]
    page_len_u = [cm_to_units(min(page_cm, a.shape[0] * s + 0.5))
                  for a, s in zip(page_arrays, scales)]
    width_u = cm_to_units(width_cm)
    gap_u = cm_to_units(gap_cm)

    # 生成灰度模板并按页做 NCC
    report("正在识别图稿位置（%d 张 / %d 页）…" % (len(items), len(page_arrays)))
    cands: List[tuple] = []
    for k, item in enumerate(items):
        check_stop()
        with Image.open(str(item.path)) as im:
            base_img = ImageOps.exif_transpose(im).convert("L").copy()
        for page, matcher in enumerate(matchers):
            scale = scales[page]
            pw = max(1, int(round(item.actual_w_cm / scale)))
            ph = max(1, int(round(item.actual_h_cm / scale)))
            gray = np.asarray(base_img.resize((pw, ph), Image.BILINEAR), dtype=np.float32)
            for angle, ncc, w, h in matcher.maps(gray):
                for value, x, y in _peaks(ncc, h, w):
                    cands.append((value, k, page, angle, x, y, w, h))
        if (k + 1) % 5 == 0 or k + 1 == len(items):
            report("正在识别图稿位置… %d/%d" % (k + 1, len(items)))
    if not cands:
        raise ReferenceImportError("参考图中未识别到任何图稿，请确认参考图包含整幅排布。")

    # 置信优先、再按面积排序；落位允许毫米级测量误差，随后由 CP-SAT 修正。
    areas = {k: it.actual_w_cm * it.actual_h_cm for k, it in enumerate(items)}
    placed: Dict[int, tuple] = {}
    used: Dict[int, list] = {p: [] for p in range(len(page_arrays))}
    ordered = sorted(cands, key=lambda c: (c[0] < _CONFIDENT, -areas[c[1]], -c[0]))

    def place_pass(relax_cm: float):
        relax = cm_to_units(relax_cm)
        for value, k, page, angle, x, y, w, h in ordered:
            if k in placed:
                continue
            scale = scales[page]
            rect = (cm_to_units(x * scale), cm_to_units(y * scale),
                    cm_to_units(w * scale), cm_to_units(h * scale))
            if not _fits(rect, used[page], width_u, page_len_u[page], gap_u, relax):
                continue
            rotated = angle in (90, 270)
            pw, ph = ((items[k].actual_h_cm, items[k].actual_w_cm) if rotated
                      else (items[k].actual_w_cm, items[k].actual_h_cm))
            placed[k] = (page, angle, rect[0], rect[1], cm_to_units(pw), cm_to_units(ph))
            used[page].append((rect[0], rect[1], cm_to_units(pw), cm_to_units(ph)))

    place_pass(_GAP_RELAX_CM)

    # 个别图稿没有可用候选时，用 packer 填入空档。
    missing = [k for k in range(len(items)) if k not in placed]
    if missing:
        from .packer import _ItemRect, _Packed, _free_from_placed, _insert_into

        for page in range(len(page_arrays)):
            if not missing:
                break
            packed = [_Packed(items[k], placed[k][2], placed[k][3],
                              placed[k][4], placed[k][5], placed[k][1] in (90, 270))
                      for k in placed if placed[k][0] == page]
            still = []
            for k in sorted(missing, key=lambda k: -areas[k]):
                ir = _ItemRect(items[k], cm_to_units(items[k].actual_w_cm),
                               cm_to_units(items[k].actual_h_cm))
                ok = False
                # 参考图测量误差会让真实空档比标准间距小几毫米，
                # 先按标准间距塞入，塞不下时缩小间距，最后统一由 CP-SAT 推开。
                for g_try in (gap_u, max(1, gap_u // 2), 1):
                    free_try = _free_from_placed(packed, width_u, page_len_u[page], g_try)
                    for mode in ("bssf", "baf", "bl"):
                        ok2, new_packed, _new_free = _insert_into(
                            list(packed), list(free_try), ir, width_u,
                            page_len_u[page], g_try, mode)
                        if ok2:
                            packed = new_packed
                            p = packed[-1]
                            placed[k] = (page, 90 if p.rotated else 0, p.x, p.y, p.w, p.h)
                            ok = True
                            break
                    if ok:
                        break
                if not ok:
                    still.append(k)
            missing = still
    if missing:
        names = "、".join(items[k].filename for k in missing[:6])
        raise ReferenceImportError(
            "有 %d 张图稿无法在参考图中定位：%s%s。请确认参考图包含完整排布，"
            "或参考图与当前批次图稿一致。"
            % (len(missing), names, "…" if len(missing) > 6 else ""))

    # CP-SAT 毫米级修正：先小范围微调，不够再放宽。
    report("正在校正图稿间距…")
    final: Dict[int, tuple] = {}
    for page in range(len(page_arrays)):
        check_stop()
        ps = [(k, v[2], v[3], v[4], v[5], v[1])
              for k, v in placed.items() if v[0] == page]
        bad = 0
        for i in range(len(ps)):
            for j in range(i + 1, len(ps)):
                a, b = ps[i], ps[j]
                if not (a[1] + a[3] + gap_u <= b[1] or b[1] + b[3] + gap_u <= a[1]
                        or a[2] + a[4] + gap_u <= b[2] or b[2] + b[4] + gap_u <= a[2]):
                    bad += 1
        if bad:
            report("第 %d 页有 %d 处间距偏差，正在校正…" % (page + 1, bad))
        solved = _repair_cpsat(ps, width_u, page_len_u[page], gap_u,
                               bound_u=cm_to_units(1.0),
                               deadline=started + 240.0)
        if solved is None:
            solved = _repair_cpsat(ps, width_u, page_len_u[page], gap_u,
                                   bound_u=cm_to_units(4.0),
                                   deadline=started + 300.0)
        if solved is None:
            raise ReferenceImportError(
                "第 %d 页图稿间距无法在参考位置附近修正，请确认参考图中的图稿没有重叠。"
                % (page + 1))
        for k, x, y, w, h, angle in solved:
            final[k] = (page, angle, x, y, w, h)

    low_scores: List[Tuple[str, float]] = []
    best_score: Dict[int, float] = {}
    for value, k, *_rest in cands:
        best_score[k] = max(best_score.get(k, -1.0), value)
    for k, item in enumerate(items):
        score = best_score.get(k, 0.0)
        if score < _CONFIDENT:
            low_scores.append((item.filename, score))
    low_scores.sort(key=lambda t: t[1])

    entries = []
    for k, item in enumerate(items):
        page, angle, x, y, w, h = final[k]
        entries.append({
            "filename": item.filename,
            "w_cm": round(item.actual_w_cm, 3),
            "h_cm": round(item.actual_h_cm, 3),
            "page": page + 1,
            "x_cm": round(units_to_cm(x), 2),
            "y_cm": round(units_to_cm(y), 2),
            "placed_w_cm": round(units_to_cm(w), 3),
            "placed_h_cm": round(units_to_cm(h), 3),
        })
    name = getattr(getattr(scan, "folder", None), "name", "batch")
    template = {
        "name": "%s_reference" % name,
        "note": "由人工参考排布图自动生成",
        "roll_width_cm": width_cm,
        "page_length_cm": page_cm,
        "gap_cm": gap_cm,
        "items": entries,
    }

    from .layout_templates import build_pages
    pages = build_pages(template, scan, width_cm, page_cm, gap_cm)
    if pages is None:
        raise ReferenceImportError("生成的模板未通过越界/重叠/间距校验，请更换更清晰的参考图重试。")
    material = (len(pages) - 1) * page_cm + pages[-1].used_length_cm
    area = sum(p.packed_area_cm2 for p in pages)
    return TemplateImportResult(
        template=template,
        material_cm=material,
        utilization=(area / (width_cm * material) * 100.0) if material > 0 else 0.0,
        page_count=len(pages),
        low_scores=low_scores,
        elapsed_sec=time.monotonic() - started,
    )
