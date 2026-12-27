"""Version-bound reading coverage, independent of model claims and text storage.

The caller acknowledges only observations it actually delivered. This module
stores ranges and fingerprints, never a second copy of the knowledge body.
"""
from __future__ import annotations

import copy


def merge_intervals(intervals, start, end):
    """Merge half-open, actually observed ranges; overlap never adds progress."""
    rows = [list(r) for r in intervals] + [[start, end]]
    if any(len(r) != 2 or any(type(n) is not int or n < 0 for n in r) or r[1] < r[0] for r in rows):
        raise ValueError("invalid_reading_range")
    result = []
    for a, b in sorted(rows):
        if a == b:
            continue
        if result and a <= result[-1][1]:
            result[-1][1] = max(result[-1][1], b)
        else:
            result.append([a, b])
    return result


def coverage_status(length, intervals, *, empty_seen=False):
    if type(length) is not int or length < 0:
        raise ValueError("invalid_reading_length")
    merged = merge_intervals(intervals, 0, 0)
    if any(end > length for _, end in merged):
        raise ValueError("reading_range_outside_field")
    missing, position = [], 0
    for start, end in merged:
        if position < start:
            missing.append([position, start])
        position = end
    if position < length:
        missing.append([position, length])
    complete = not missing and (length > 0 or empty_seen is True)
    return {"length": length, "read_chars": sum(b - a for a, b in merged),
            "complete": complete, "next_offset": None if complete else missing[0][0] if missing else 0,
            "missing": missing}


class CoverageLedger:
    """Caller-owned trusted receipts; restoring requires live descriptor checks."""

    def __init__(self):
        self.entries = {}

    def bind(self, key, snapshot, fields, name):
        old = self.entries.get(key)
        if old is not None and old["snapshot"] == snapshot and old["fields"] == fields and not old.get("invalidated"):
            return old
        entry = {"snapshot": copy.deepcopy(snapshot), "fields": copy.deepcopy(fields), "name": str(name)[:120],
                 "ranges": {field: [] for field in fields}, "empty_seen": [], "invalidated": False}
        self.entries[key] = entry
        return entry

    def invalidate(self, key):
        entry = self.entries.get(key)
        if entry is not None:
            entry["ranges"] = {field: [] for field in entry["fields"]}
            entry["empty_seen"] = []
            entry["invalidated"] = True

    def acknowledge(self, key, field, start, end):
        entry = self.entries[key]
        if entry.get("invalidated") or field not in entry["fields"]:
            raise ValueError("reading_material_invalidated")
        length = entry["fields"][field]["length"]
        if type(start) is not int or type(end) is not int or not 0 <= start <= end <= length:
            raise ValueError("invalid_reading_range")
        entry["ranges"][field] = merge_intervals(entry["ranges"][field], start, end)
        if length == 0 and field not in entry["empty_seen"]:
            entry["empty_seen"].append(field)

    def status(self, key):
        entry = self.entries[key]
        fields = [{"field": field, **coverage_status(spec["length"], entry["ranges"][field],
                    empty_seen=field in entry["empty_seen"])} for field, spec in entry["fields"].items()]
        complete = bool(fields) and not entry.get("invalidated") and all(f["complete"] for f in fields)
        snap = entry["snapshot"]
        return {"kind": snap["kind"], "id": snap["id"], "name": entry["name"], "version": snap["version"],
                "read_only": bool(entry.get("read_only")),
                "covered_chars": sum(f["read_chars"] for f in fields),
                "total_chars": sum(f["length"] for f in fields), "complete": complete,
                "status": "invalidated" if entry.get("invalidated") else "complete" if complete else "partial",
                "fields": fields}

    def restore_entry(self, key, saved, snapshot, fields, name):
        entry = self.bind(key, snapshot, fields, name)
        if not isinstance(saved, dict) or saved.get("snapshot") != snapshot or saved.get("fields") != fields:
            self.invalidate(key)
            return False
        ranges, empties = saved.get("ranges"), saved.get("empty_seen")
        if (not isinstance(ranges, dict) or set(ranges) != set(fields) or not isinstance(empties, list)
                or any(field not in fields or fields[field]["length"] != 0 for field in empties)):
            self.invalidate(key)
            return False
        try:
            checked = {}
            for field, spec in fields.items():
                if not isinstance(ranges[field], list):
                    raise ValueError("invalid_reading_range")
                coverage_status(spec["length"], ranges[field], empty_seen=field in empties)
                checked[field] = merge_intervals(ranges[field], 0, 0)
        except (TypeError, ValueError):
            self.invalidate(key)
            return False
        entry["ranges"] = checked
        entry["empty_seen"] = list(dict.fromkeys(empties))
        entry["invalidated"] = bool(saved.get("invalidated"))
        return not entry["invalidated"]
