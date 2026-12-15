"""Offline release gate. Stdlib only; output contains locations, never matched values.

Usage: python -B scripts/leak_scan.py STAGING [--config PRIVATE_JSON] [--allow JSON]
Exit: 0 clean, 1 findings, 2 incomplete scan or invalid input (also blocks release).
Private config: {"account_prefixes": ["example-owner"]}. Default: the environment
variable LEAK_SCAN_CONFIG, otherwise STAGING.parent/leak_scan.private.json.
Keep this file outside the staging tree. An absent default config is optional;
an explicitly requested missing config is an error.
Allow file: {"rules": [{"path": "docs/example.md", "line": 3,
"category": "email", "reason": "synthetic example"}]}. Paths are case-sensitive
POSIX relative globs; line is optional. Categories are exact, not wildcards.
The scanner deliberately reports potential hex/base64 keys, including hashes.
Review each false positive with a narrow, justified allow rule.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys


CATEGORIES = (
    "email", "private_ip", "workspace_path", "machine", "account_prefix",
    "token_sk", "token_github", "token_slack", "token_aws", "token_hex", "token_base64",
)
PATTERNS = {
    "email": re.compile(r"(?<![\w.+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+", re.I),
    "workspace_path": re.compile(r"(?<![\w])F:(?:\\+|/)AI(?=$|[\\/\s\"'<>:.,;)}\]])", re.I),
    "machine": re.compile(r"(?<![A-Za-z0-9])(?:local-box|remote-box|PCS|shared-box)(?![A-Za-z0-9])|MacBook", re.I),
    "token_sk": re.compile(r"(?<![\w-])s\x6b-[A-Za-z0-9_-]{8,}(?![\w-])"),
    "token_github": re.compile(r"(?<!\w)(?:gh\x70_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})(?!\w)"),
    "token_slack": re.compile(r"(?<!\w)xoxb-[A-Za-z0-9-]{10,}(?![\w-])"),
    "token_aws": re.compile(r"(?<!\w)AKIA[A-Z0-9]{16}(?!\w)"),
    "token_hex": re.compile(r"(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])"),
    "token_base64": re.compile(r"(?<![A-Za-z0-9_+/-])[A-Za-z0-9_+/-]{40,}={0,2}(?![A-Za-z0-9_+/=-])"),
}
IP_RE = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in ("10.10.0.0/16", "10.0.0.0/8", "100.64.0.0/10"))


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    line: int
    category: str


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    allowed: list[Finding] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    files: int = 0
    binary: int = 0

    @property
    def exit_code(self):
        return 2 if self.errors else (1 if self.findings else 0)


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_prefixes(root, config=None):
    supplied = config is not None or "LEAK_SCAN_CONFIG" in os.environ
    raw = config if config is not None else os.environ.get("LEAK_SCAN_CONFIG")
    path = Path(raw) if raw is not None else root.parent / "leak_scan.private.json"
    path = path.resolve()
    if path.is_relative_to(root):
        raise ValueError("private_config_must_be_outside_scan_root")
    if not path.exists() and not supplied:
        return []
    value = _json(path)
    if not isinstance(value, dict) or set(value) != {"account_prefixes"}:
        raise ValueError("invalid_private_config")
    prefixes = value["account_prefixes"]
    if not isinstance(prefixes, list) or any(not isinstance(p, str) or not p.strip() for p in prefixes):
        raise ValueError("invalid_account_prefixes")
    return prefixes


def load_allow(path):
    if path is None:
        return []
    doc = _json(path)
    if not isinstance(doc, dict) or set(doc) != {"rules"} or not isinstance(doc["rules"], list):
        raise ValueError("invalid_allow_file")
    for rule in doc["rules"]:
        if not isinstance(rule, dict) or not {"path", "category", "reason"} <= set(rule) <= {"path", "category", "reason", "line"}:
            raise ValueError("invalid_allow_rule")
        if (not isinstance(rule["path"], str) or not rule["path"] or "\\" in rule["path"]
                or rule["path"].startswith("/") or ":" in rule["path"] or ".." in rule["path"].split("/")):
            raise ValueError("allow_path_must_be_relative_posix_glob")
        if not isinstance(rule["category"], str) or rule["category"] not in CATEGORIES:
            raise ValueError("unknown_allow_category")
        if not isinstance(rule["reason"], str) or not rule["reason"].strip():
            raise ValueError("allow_reason_required")
        if "line" in rule and (type(rule["line"]) is not int or rule["line"] < 1):
            raise ValueError("invalid_allow_line")
    return doc["rules"]


def line_categories(text, prefixes=()):
    found = {kind for kind, pattern in PATTERNS.items() if pattern.search(text)}
    # A hex string is already reported as token_hex, avoid duplicate base64 classification.
    if "token_base64" in found and not any(
            not re.fullmatch(r"[0-9a-fA-F]+", m.group())
            for m in PATTERNS["token_base64"].finditer(text)):
        found.remove("token_base64")
    for match in IP_RE.finditer(text):
        try:
            addr = ipaddress.ip_address(match.group())
        except ValueError:
            continue
        if any(addr in net for net in PRIVATE_NETS):
            found.add("private_ip")
    # Literal, case-insensitive substring matching also catches account suffix variants.
    if any(p.casefold() in text.casefold() for p in prefixes):
        found.add("account_prefix")
    return found


def _linked(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _encoding(sample):
    if sample.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return "utf-32"
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    if b"\x00" in sample:
        # BOM-less UTF-16 ASCII text has zeros consistently on one byte parity.
        for parity, name in ((1, "utf-16-le"), (0, "utf-16-be")):
            lane = sample[parity::2]
            if lane and lane.count(0) / len(lane) > .8:
                return name
        return None
    if sample and sum(b < 32 and b not in (9, 10, 12, 13, 27) for b in sample) / len(sample) > .05:
        return None
    return "utf-8-sig"


def scan(root, *, config=None, allow=None, workers=8):
    root = Path(root).absolute()
    report = Report()
    try:
        if _linked(root):
            raise ValueError("linked_scan_root")
        root = root.resolve()
        if not root.is_dir():
            raise ValueError("scan_root_must_be_directory")
        if type(workers) is not int or not 1 <= workers <= 32:
            raise ValueError("invalid_worker_count")
        prefixes = load_prefixes(root, config)
        rules = load_allow(allow)
    except (OSError, ValueError, TypeError):
        report.errors.append(("<input>", "invalid_root_config_or_allow"))
        return report

    def walk_error(exc):
        # Avoid disclosing an outside path or the content of a failing config file.
        try:
            rel = Path(exc.filename).relative_to(root).as_posix()
        except (TypeError, ValueError):
            rel = "<directory>"
        report.errors.append((rel, type(exc).__name__))

    def paths():
        for base, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
            dirs.sort()
            for name in dirs[:]:
                path = Path(base) / name
                try:
                    if _linked(path):
                        dirs.remove(name)
                        report.errors.append((path.relative_to(root).as_posix(), "linked_directory"))
                except OSError as exc:
                    dirs.remove(name)
                    report.errors.append((path.relative_to(root).as_posix(), type(exc).__name__))
            for name in sorted(names):
                yield Path(base) / name

    def inspect_file(path):
        part = Report()
        rel = path.relative_to(root).as_posix()
        try:
            if _linked(path) or not stat.S_ISREG(path.stat().st_mode):
                part.errors.append((rel, "linked_or_special_file"))
                return part
            before = path.stat()
            with path.open("rb") as raw:
                encoding = _encoding(raw.read(8192))
                if encoding is None:
                    part.binary += 1
                    return part
                raw.seek(0)
                part.files += 1
                # Replacement decoding preserves ASCII leak patterns in legacy text.
                with io.TextIOWrapper(raw, encoding=encoding, errors="replace") as stream:
                    for number, line in enumerate(stream, 1):
                        for kind in sorted(line_categories(line, prefixes)):
                            hit = Finding(rel, number, kind)
                            permitted = any(fnmatchcase(rel, r["path"]) and kind == r["category"]
                                            and ("line" not in r or number == r["line"]) for r in rules)
                            (part.allowed if permitted else part.findings).append(hit)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                part.errors.append((rel, "changed_during_scan"))
        except (OSError, ValueError) as exc:
            part.errors.append((rel, type(exc).__name__))
        return part

    def merge(part):
        report.files += part.files
        report.binary += part.binary
        report.findings.extend(part.findings)
        report.allowed.extend(part.allowed)
        report.errors.extend(part.errors)

    if workers == 1:
        for path in paths():
            merge(inspect_file(path))
    else:
        # Bound both open handles and pending futures; do not queue 400k files.
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = set()
            for path in paths():
                pending.add(pool.submit(inspect_file, path))
                if len(pending) >= workers * 4:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        merge(future.result())
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    merge(future.result())
    report.findings.sort()
    report.allowed.sort()
    report.errors.sort()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--config", type=Path, help="private account-prefix JSON, outside scanned folder")
    parser.add_argument("--allow", type=Path, help="reviewed exceptions JSON")
    parser.add_argument("--workers", type=int, default=8, help="bounded file readers, 1..32 (default 8)")
    args = parser.parse_args(argv)
    report = scan(args.folder, config=args.config, allow=args.allow, workers=args.workers)
    for hit in report.findings:
        print(f"{hit.path}:{hit.line}:{hit.category}")
    for path, kind in report.errors:
        print(f"ERROR:{path}:{kind}", file=sys.stderr)
    counts = dict(sorted(Counter(h.category for h in report.findings).items()))
    print(json.dumps({"files": report.files, "binary": report.binary, "findings": len(report.findings),
                      "allowed": len(report.allowed), "errors": len(report.errors), "categories": counts},
                     sort_keys=True), file=sys.stderr)
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
