"""Persist the best layout for identical artwork and settings."""
import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from .models import LayoutResult, Placement, RollLayout, Suggestion


def fingerprint(scan, width, length, gap, single_roll, page_mode, cpsat_cutting):
    items = []
    for item in sorted(scan.items, key=lambda i: i.index):
        digest = hashlib.sha256()
        with item.path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
        data = asdict(item)
        data['path'] = str(item.path.resolve())
        data['content_sha256'] = digest.hexdigest()
        items.append(data)
    payload = [1, str(scan.folder.resolve()), scan.expected_count, scan.folder_note,
               items, width, length, gap, single_roll, page_mode, cpsat_cutting]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _quality(result):
    # 与 anytime / parallel_pack 的择优口径统一，避免历史缓存回退到
    # 「新口径下更差」的旧结果。page_mode 由 result 自身携带，无需改签名。
    from .parallel_pack import quality_key
    key = quality_key(result, single_roll=not result.page_mode)
    if result.rolls and (result.page_mode or len(result.rolls) == 1):
        from .report import _roll_void
        return (*key, round(sum(_roll_void(r)[1] for r in result.rolls), 6))
    return key


def _encode(result):
    data = asdict(result)
    data.pop('folder')
    data['items'] = [i.index for i in result.items]
    data['unplaced'] = [i.index for i in result.unplaced]
    data['excluded'] = [i.index for i in result.excluded]
    for roll, original in zip(data['rolls'], result.rolls):
        for placement, source in zip(roll['placements'], original.placements):
            placement['item'] = source.item.index
    return data


def _decode(data, scan):
    by_index = {item.index: item for item in scan.items}
    data = dict(data)
    data['folder'] = scan.folder
    for key in ('items', 'unplaced', 'excluded'):
        data[key] = [by_index[index] for index in data[key]]
    data['suggestions'] = [Suggestion(**s) for s in data['suggestions']]
    rolls = []
    for raw in data['rolls']:
        raw = dict(raw)
        raw['placements'] = [Placement(**{**p, 'item': by_index[p['item']]}) for p in raw['placements']]
        rolls.append(RollLayout(**raw))
    data['rolls'] = rolls
    return LayoutResult(**data)


def choose_and_save(scan, result, key, directory=None):
    directory = Path(directory) if directory else Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'AutoLayoutOffline' / 'layout_history'
    path = directory / (key + '.json')
    metadata_only = False
    try:
        with path.open(encoding='utf-8') as stream:
            old = _decode(json.load(stream), scan)
        old_key, new_key = _quality(old), _quality(result)
        if old_key <= new_key:
            old.elapsed_sec = result.elapsed_sec
            if old_key < new_key or old.polish_passes >= result.polish_passes:
                return old
            # Preserve the incumbent coordinates on ties. Only advance the search.
            old.polish_passes = result.polish_passes
            result = old
            metadata_only = True
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=directory, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(_encode(result), stream, ensure_ascii=False, allow_nan=False)
            os.replace(name, path)
            if metadata_only:
                return result
            try:
                from .skeleton_cluster import refresh_auto_patterns
                refresh_auto_patterns()
            except Exception:
                pass
        finally:
            if os.path.exists(name):
                os.unlink(name)
    except (OSError, ValueError, TypeError):
        pass
    return result
