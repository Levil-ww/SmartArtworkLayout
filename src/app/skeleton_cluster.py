"""P3 自动聚类骨架模式：从高利用率历史布局提取结构签名并去重。

聚类键：卷宽、页数、长条短边序列。同一键内保留利用率最高的布局作为代表；
列 x/宽度作为附加签名，避免把结构明显不同的布局合并。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Iterable, List, Optional, Tuple


CACHE_VERSION = 4


def history_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local) / "AutoLayoutOffline" / "layout_history"


def user_patterns_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local) / "AutoLayoutOffline" / "patterns"


def auto_pattern_dir() -> Path:
    return user_patterns_dir() / "auto"


def config_path() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local) / "AutoLayoutOffline" / "skeleton_cluster.json"


def load_config() -> dict:
    data = {"threshold": 0.95, "min_items": 10, "max_clusters": 20}
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data["threshold"] = min(1.0, max(0.5, float(raw.get("threshold", 0.95))))
            data["min_items"] = max(1, int(raw.get("min_items", 10)))
            data["max_clusters"] = max(1, int(raw.get("max_clusters", 20)))
    except (OSError, ValueError, TypeError):
        pass
    return data


def save_config(threshold: float, min_items: int, max_clusters: int = 20) -> None:
    data = {"threshold": min(1.0, max(0.5, float(threshold))),
            "min_items": max(1, int(min_items)),
            "max_clusters": max(1, int(max_clusters))}
    try:
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _roll_used(roll: dict) -> float:
    if "used_length_cm" in roll:
        try:
            return float(roll["used_length_cm"])
        except (TypeError, ValueError):
            pass
    return max((float(p.get("y_cm", 0)) + float(p.get("h_cm", 0))
                for p in roll.get("placements", [])), default=0.0)


def layout_utilization(data: dict) -> float:
    rolls = data.get("rolls") or []
    if not rolls:
        return 0.0
    area = 0.0
    for roll in rolls:
        for p in roll.get("placements", []):
            try:
                area += float(p["w_cm"]) * float(p["h_cm"])
            except (KeyError, TypeError, ValueError):
                continue
    try:
        width = float(data["roll_width_cm"])
    except (KeyError, TypeError, ValueError):
        return 0.0
    if data.get("page_mode"):
        page_len = float(data.get("roll_length_cm") or rolls[0].get("max_length_cm") or 0)
        if page_len <= 0:
            return 0.0
        used = (len(rolls) - 1) * page_len + _roll_used(rolls[-1])
    else:
        used = sum(_roll_used(r) for r in rolls)
    return area / (width * used) if width > 0 and used > 0 else 0.0


def _columns(entries: Iterable[dict]) -> List[dict]:
    groups: dict[tuple, list] = {}
    for e in entries:
        try:
            key = (int(e["page"]), round(float(e["x_cm"])))
            w = float(e.get("placed_w_cm", e["w_cm"]))
        except (KeyError, TypeError, ValueError):
            continue
        groups.setdefault(key, []).append(w)
    return [{"page": k[0], "x_cm": float(k[1]), "width_cm": max(v)}
            for k, v in sorted(groups.items())]


def pattern_from_history(data: dict, source: Path) -> Optional[dict]:
    rolls = data.get("rolls") or []
    if not rolls:
        return None
    try:
        width = float(data["roll_width_cm"])
        page_len = float(data.get("roll_length_cm") or rolls[0].get("max_length_cm"))
        gap = float(data.get("gap_cm", 0.3))
    except (KeyError, TypeError, ValueError):
        return None
    entries = []
    for roll in rolls:
        try:
            page = int(roll.get("index", 1))
        except (TypeError, ValueError):
            page = 1
        for p in roll.get("placements", []):
            try:
                w = float(p["w_cm"])
                h = float(p["h_cm"])
                x = float(p["x_cm"])
                y = float(p["y_cm"])
            except (KeyError, TypeError, ValueError):
                continue
            entries.append({
                "w_cm": round(w, 2), "h_cm": round(h, 2),
                "page": page, "x_cm": round(x, 2), "y_cm": round(y, 2),
                "placed_w_cm": round(w, 2), "placed_h_cm": round(h, 2),
            })
    if not entries:
        return None
    entries.sort(key=lambda e: (e["page"], e["y_cm"], e["x_cm"]))
    longs = sorted({round(min(e["w_cm"], e["h_cm"]), 1) for e in entries
                    if max(e["w_cm"], e["h_cm"]) > 1.5 * width})
    util = layout_utilization(data)
    return {
        "name": "auto_" + source.stem[:10],
        "note": "自动聚类：%s，利用率 %.2f%%" % (source.name, util * 100),
        "roll_width_cm": width,
        "page_length_cm": page_len,
        "gap_cm": gap,
        "long_bar_widths": longs,
        "columns": _columns(entries),
        "items": entries,
        "source_file": source.name,
        "source_utilization": round(util, 6),
        "source_items": len(entries),
    }


def pattern_from_template(data: dict, source: Path) -> Optional[dict]:
    """把人工参考/模板转换为自动模式原型，避免模式只能从高分历史自举。"""
    try:
        width = float(data["roll_width_cm"])
        page_len = float(data["page_length_cm"])
        gap = float(data.get("gap_cm", 0.3))
    except (KeyError, TypeError, ValueError):
        return None
    entries = []
    for e in data.get("items") or []:
        try:
            w = float(e.get("placed_w_cm", e["w_cm"]))
            h = float(e.get("placed_h_cm", e["h_cm"]))
            entries.append({
                "w_cm": round(w, 2), "h_cm": round(h, 2),
                "page": int(e.get("page", 1)),
                "x_cm": round(float(e["x_cm"]), 2),
                "y_cm": round(float(e["y_cm"]), 2),
                "placed_w_cm": round(w, 2), "placed_h_cm": round(h, 2),
            })
        except (KeyError, TypeError, ValueError):
            continue
    if not entries:
        return None
    entries.sort(key=lambda e: (e["page"], e["y_cm"], e["x_cm"]))
    longs = sorted({round(min(e["w_cm"], e["h_cm"]), 1) for e in entries
                    if max(e["w_cm"], e["h_cm"]) > 1.5 * width})
    return {
        "name": "proto_" + source.stem,
        "note": "人工参考原型：%s" % source.name,
        "roll_width_cm": width,
        "page_length_cm": page_len,
        "gap_cm": gap,
        "long_bar_widths": longs,
        "columns": _columns(entries),
        "items": entries,
        "source_file": source.name,
        "source_items": len(entries),
    }


def prototype_patterns() -> List[dict]:
    """读取 templates/ 下的人工验证布局，作为自动聚类的原型输入。"""
    try:
        from .layout_templates import load_templates
    except Exception:
        return []
    out = []
    for path, data in load_templates():
        pattern = pattern_from_template(data, path)
        if pattern is not None:
            out.append(pattern)
    return out


def cluster_signature(pattern: dict) -> Tuple:
    try:
        width = round(float(pattern.get("roll_width_cm", 0)), 1)
    except (TypeError, ValueError):
        width = 0.0
    pages = 0
    for e in pattern.get("items", []):
        try:
            pages = max(pages, int(e.get("page", 1)))
        except (TypeError, ValueError):
            pass
    longs = tuple(round(float(v), 1) for v in (pattern.get("long_bar_widths") or []))
    return width, pages, longs


def _column_sets(pattern: dict) -> dict:
    out = {}
    for e in pattern.get("items", []):
        try:
            page = int(e["page"])
            x = round(float(e["x_cm"]))
        except (KeyError, TypeError, ValueError):
            continue
        out.setdefault(page, set()).add(x)
    return out


def _column_distance(a: dict, b: dict) -> float:
    ca, cb = _column_sets(a), _column_sets(b)
    pages = set(ca) | set(cb)
    total = 0.0
    n = 0
    for page in pages:
        sa, sb = ca.get(page, set()), cb.get(page, set())
        if not sa or not sb:
            return 99.0
        for x in sa:
            total += min(abs(x - y) for y in sb)
            n += 1
    return total / n if n else 99.0


def cluster_patterns(patterns: List[dict], max_clusters: int = 20,
                     column_tol: float = 3.0) -> List[dict]:
    """按结构签名分组；同组内按列 x 距离选代表，优先高利用率。"""
    groups: dict[Tuple, List[dict]] = {}
    for p in patterns:
        groups.setdefault(cluster_signature(p), []).append(p)
    out: List[dict] = []
    for key, group in sorted(groups.items(), key=lambda kv: (-max(
            float(p.get("source_utilization", 0)) for p in kv[1]), kv[0])):
        group.sort(key=lambda p: -float(p.get("source_utilization", 0)))
        reps: List[dict] = []
        for p in group:
            if all(_column_distance(p, r) > column_tol for r in reps):
                reps.append(p)
        for i, rep in enumerate(reps):
            item = dict(rep)
            item["cluster_key"] = list(key)
            item["cluster_size"] = len(group)
            if i > 0:
                item["name"] = "%s_%d" % (item.get("name", "auto"), i + 1)
            out.append(item)
            if len(out) >= max_clusters:
                return out
    return out


def collect_history_patterns(directory: Optional[Path] = None,
                             threshold: float = 0.95,
                             min_items: int = 10) -> List[dict]:
    directory = directory or history_dir()
    if not directory.is_dir():
        return []
    patterns: List[dict] = []
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith(".") or path.name.startswith("_"):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("unplaced"):
            continue
        util = layout_utilization(data)
        if util < threshold:
            continue
        pattern = pattern_from_history(data, path)
        if pattern is None or len(pattern["items"]) < min_items:
            continue
        patterns.append(pattern)
    return patterns


def _load_cache(path: Path, threshold: float, min_items: int) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
        data = None
    if data is not None and (abs(float(data.get("threshold", -1)) - threshold) > 1e-9
                             or int(data.get("min_items", -1)) != min_items):
        data = None
    if data is None:
        return {"version": CACHE_VERSION, "threshold": threshold,
                "min_items": min_items, "sources": {}}
    if not isinstance(data.get("sources"), dict):
        data["sources"] = {}
    return data


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _save_cache(path: Path, cache: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def collect_history_patterns_incremental(directory: Optional[Path] = None,
                                         cache_path: Optional[Path] = None,
                                         threshold: float = 0.95,
                                         min_items: int = 10,
                                         force: bool = False) -> Tuple[List[dict], bool]:
    """增量扫描历史目录；只解析新增/变化文件，返回 (模式, 是否有变化)。"""
    directory = directory or history_dir()
    cache_path = cache_path or (auto_pattern_dir() / ".cluster_index.json")
    cache = ({"version": CACHE_VERSION, "threshold": threshold,
              "min_items": min_items, "sources": {}}
             if force else _load_cache(cache_path, threshold, min_items))
    old_sources = cache["sources"]
    new_sources = {}
    changed = force
    if not directory.is_dir():
        if old_sources:
            changed = True
        cache["sources"] = {}
        if changed:
            _save_cache(cache_path, cache)
        return [], changed

    for path in sorted(directory.glob("*.json")):
        if path.name.startswith(".") or path.name.startswith("_"):
            continue
        name = path.name
        try:
            stat = path.stat()
            digest = _file_sha256(path)
        except OSError:
            continue
        old = old_sources.get(name)
        # 内容哈希优先：即使 mtime/size 相同，只要内容变了也能发现。
        if (not force and old is not None
                and old.get("content_sha256") == digest
                and "pattern" in old):
            new_sources[name] = {**old, "mtime_ns": stat.st_mtime_ns,
                                 "size": stat.st_size}
            continue
        changed = True
        entry = {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size,
                 "content_sha256": digest, "pattern": None}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            new_sources[name] = entry
            continue
        if not isinstance(data, dict) or data.get("unplaced"):
            new_sources[name] = entry
            continue
        util = layout_utilization(data)
        entry["util"] = round(util, 6)
        if util < threshold:
            new_sources[name] = entry
            continue
        pattern = pattern_from_history(data, path)
        if pattern is not None and len(pattern["items"]) >= min_items:
            entry["pattern"] = pattern
        new_sources[name] = entry
    if set(old_sources) != set(new_sources):
        changed = True
    cache["sources"] = new_sources
    if changed:
        _save_cache(cache_path, cache)
    return [v["pattern"] for v in new_sources.values() if isinstance(v.get("pattern"), dict)], changed


def write_clusters(patterns: List[dict], out_dir: Path) -> List[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for i, pattern in enumerate(patterns):
        path = out_dir / ("auto_%02d.json" % i)
        payload = json.dumps(pattern, ensure_ascii=False, indent=2)
        try:
            if not path.exists() or path.read_text(encoding="utf-8") != payload:
                path.write_text(payload, encoding="utf-8")
            written.append(path)
        except OSError:
            pass
    keep = {p.name for p in written}
    for old in out_dir.glob("auto_*.json"):
        if old.name not in keep:
            try:
                old.unlink()
            except OSError:
                pass
    return written


def auto_cluster(directory: Optional[Path] = None, out_dir: Optional[Path] = None,
                 threshold: Optional[float] = None, min_items: Optional[int] = None,
                 max_clusters: Optional[int] = None, force: bool = False) -> List[Path]:
    cfg = load_config()
    if threshold is None:
        threshold = cfg["threshold"]
    if min_items is None:
        min_items = cfg["min_items"]
    if max_clusters is None:
        max_clusters = cfg["max_clusters"]
    out = out_dir or auto_pattern_dir()
    cache_path = out / ".cluster_index.json"
    patterns, changed = collect_history_patterns_incremental(
        directory, cache_path, threshold, min_items, force)
    # 人工参考/模板始终作为原型参与聚类，避免低分批次无法自举。
    patterns = prototype_patterns() + patterns
    existing = sorted(out.glob("auto_*.json"))
    if not changed and existing:
        # 旧缓存里可能还没有人工原型；确认后再跳过重写。
        try:
            has_proto = any("人工参考原型" in p.read_text(encoding="utf-8")[:400]
                            for p in existing)
        except OSError:
            has_proto = False
        if has_proto:
            return existing
    clustered = cluster_patterns(patterns, max_clusters)
    return write_clusters(clustered, out)


def refresh_auto_patterns() -> List[Path]:
    """布局保存后调用：增量刷新用户目录下的自动模式。"""
    try:
        return auto_cluster()
    except Exception:
        return []
