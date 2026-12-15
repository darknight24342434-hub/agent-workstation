"""Shared W5 settings for routine creation and scanning."""
import json
import os
import re
from pathlib import Path

from cronlite import get_zone

LOCAL_LLM_BASE_URL = os.environ.get("LOCAL_LLM_BASE_URL", "http://127.0.0.1:8099/v1")

DEFAULTS = {"timezone": "Asia/Taipei", "workday_start": "09:00",
            "workday_end": "18:00", "scan_interval_minutes": 5}


def load(bots):
    from statestore import no_links
    path = no_links(Path(bots) / "_runner_config.json")
    config = dict(DEFAULTS)
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("RUNNER_CONFIG: expected object")
        config.update(data)
    if not isinstance(config["timezone"], str):
        raise ValueError("RUNNER_CONFIG: timezone must be a string")
    get_zone(config["timezone"])
    for key in ("workday_start", "workday_end"):
        if not isinstance(config[key], str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", config[key]):
            raise ValueError("RUNNER_CONFIG: invalid " + key)
    if config["workday_start"] > config["workday_end"]:
        raise ValueError("RUNNER_CONFIG: workday cannot cross midnight")
    interval = config["scan_interval_minutes"]
    if type(interval) is not int or not 1 <= interval <= 1440:
        raise ValueError("RUNNER_CONFIG: scan interval must be 1..1440")
    return config


def default_hours(config, minute):
    # Endpoints are inclusive, including the configured minute boundary.
    start = int(config["workday_start"][:2]) + (minute < int(config["workday_start"][3:]))
    end = int(config["workday_end"][:2]) - (minute > int(config["workday_end"][3:]))
    # Whole-hour configurations explicitly mean the inclusive hour range 9-18.
    if config["workday_start"].endswith(":00") and config["workday_end"].endswith(":00"):
        start, end = int(config["workday_start"][:2]), int(config["workday_end"][:2])
    if start > end:
        raise ValueError("RUNNER_CONFIG: no matching hour at this minute")
    return str(start) if start == end else "%d-%d" % (start, end)
