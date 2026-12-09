"""骨架模式的命中/采用统计，供界面展示。"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Optional


def stats_path() -> Path:
    local = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(local) / "AutoLayoutOffline" / "skeleton_stats.json"


def _default() -> dict:
    return {"version": 2, "patterns": {}, "events": []}


def load_stats() -> dict:
    try:
        data = json.loads(stats_path().read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("patterns"), dict):
            if not isinstance(data.get("events"), list):
                data["events"] = []
            return data
    except (OSError, ValueError, TypeError):
        pass
    return _default()


def _save(data: dict) -> None:
    try:
        path = stats_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _entry(data: dict, name: str) -> dict:
    patterns = data.setdefault("patterns", {})
    item = patterns.setdefault(name, {
        "attempts": 0, "adopted": 0, "added": 0, "removed": 0,
        "last_batch": "", "last_time": "", "last_utilization": 0.0,
        "best_utilization": 0.0,
    })
    return item


def _touch(item: dict, batch: str, utilization: float) -> None:
    item["last_batch"] = batch
    item["last_time"] = datetime.now().isoformat(timespec="seconds")
    item["last_utilization"] = round(float(utilization), 6)
    item["best_utilization"] = max(float(item.get("best_utilization", 0.0)),
                                   float(utilization))


def _append_event(data: dict, name: str, batch: str, action: str,
                  utilization: float, added: int, removed: int) -> None:
    events = data.setdefault("events", [])
    events.append({
        "time": datetime.now().isoformat(timespec="seconds"),
        "batch": batch,
        "name": name,
        "action": action,
        "utilization": round(float(utilization), 6),
        "added": max(0, int(added)),
        "removed": max(0, int(removed)),
    })
    if len(events) > 500:
        del events[:-500]


def record_attempt(name: str, batch: str, utilization: float,
                   added: int, removed: int) -> None:
    data = load_stats()
    item = _entry(data, name)
    item["attempts"] = int(item.get("attempts", 0)) + 1
    item["added"] = int(item.get("added", 0)) + max(0, int(added))
    item["removed"] = int(item.get("removed", 0)) + max(0, int(removed))
    _touch(item, batch, utilization)
    _append_event(data, name, batch, "候选", utilization, added, removed)
    _save(data)


def record_adoption(name: str, batch: str, utilization: float,
                    added: int = 0, removed: int = 0) -> None:
    data = load_stats()
    item = _entry(data, name)
    item["adopted"] = int(item.get("adopted", 0)) + 1
    _touch(item, batch, utilization)
    _append_event(data, name, batch, "采用", utilization, added, removed)
    _save(data)


def clear_stats() -> None:
    _save(_default())


def export_stats(path) -> bool:
    try:
        from pathlib import Path
        Path(path).write_text(json.dumps(load_stats(), ensure_ascii=False, indent=2),
                              encoding="utf-8")
        return True
    except OSError:
        return False


def stats_for(name: str) -> dict:
    return load_stats().get("patterns", {}).get(name, {})
