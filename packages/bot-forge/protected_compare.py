"""Offline protected-file snapshots and comparison (standard library only)."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


def fingerprint(path):
    """Hash the same bytes that are counted; absence is explicit."""
    path = Path(path).absolute()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return dict(path=str(path), exists=False, bytes=None, sha256=None)
    return dict(path=str(path), exists=True, bytes=len(raw),
                sha256=hashlib.sha256(raw).hexdigest())


def write_json(path, value):
    raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    if path.read_bytes() != raw:
        raise OSError("PROTECTED_READBACK_MISMATCH")


def write_baseline(paths, destination):
    rows = [fingerprint(path) for path in paths]
    value = dict(schema_version=1, files=rows)
    write_json(Path(destination), value)
    return value


def output_name(value):
    """Accept a plain JSON filename, never a path or Windows stream name."""
    if not re.fullmatch(r'[^\\/:*?"<>|\x00-\x1f]+\.json', value):
        raise argparse.ArgumentTypeError(
            "output name must be a plain filename ending in .json (no path separators or reserved characters)")
    return value


def compare(before, out, out_name="protected_after.json"):
    out_name = output_name(out_name)
    before = Path(before).absolute()
    value = json.loads(before.read_text(encoding="utf-8"))
    if value.get("schema_version") != 1 or not isinstance(value.get("files"), list) or not value["files"]:
        raise ValueError("PROTECTED_BASELINE_INVALID")
    seen = set()
    for entry in value["files"]:
        path = Path(entry["path"])
        if not path.is_absolute() or str(path).casefold() in seen:
            raise ValueError("PROTECTED_BASELINE_PATH")
        seen.add(str(path).casefold())
        if entry.get("exists") is True:
            if (type(entry.get("bytes")) is not int or entry["bytes"] < 0
                    or not re.fullmatch(r"[0-9a-f]{64}", entry.get("sha256", ""))):
                raise ValueError("PROTECTED_BASELINE_HASH")
        elif entry.get("exists") is not False or entry.get("bytes") is not None or entry.get("sha256") is not None:
            raise ValueError("PROTECTED_BASELINE_ABSENCE")
    destination = Path(out).absolute() / out_name
    if destination.resolve() == before.resolve() or any(
            destination.resolve() == Path(entry["path"]).resolve() for entry in value["files"]):
        raise ValueError("PROTECTED_OUTPUT_COLLISION")
    rows = []
    for entry in value["files"]:
        error = None
        try:
            current = fingerprint(entry["path"])
        except OSError as exc:
            current = dict(exists=None, bytes=None, sha256=None)
            error = type(exc).__name__
        same = error is None and all(current[key] == entry[key] for key in ("exists", "bytes", "sha256"))
        row = dict(path=entry["path"], before_exists=entry["exists"],
                   after_exists=current["exists"], before_bytes=entry["bytes"],
                   after_bytes=current["bytes"], before_sha256=entry["sha256"],
                   after_sha256=current["sha256"], same=same)
        if error:
            row["error"] = error
        rows.append(row)
    differences = sum(not row["same"] for row in rows)
    result = dict(schema_version=1, baseline=str(before), files=rows,
                  different_files=differences, summary="PROTECTED_DIFF: %d" % differences)
    write_json(destination, result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare protected files without network access.")
    parser.add_argument("--before", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--out-name", type=output_name, default="protected_after.json")
    args = parser.parse_args(argv)
    result = compare(args.before, args.out, args.out_name)
    print(result["summary"])
    return 0 if result["different_files"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
