#!/usr/bin/env python3
"""Show live Codex account limits without a GUI, session logs or model requests."""

import json
import time
from datetime import datetime
from html import escape

from usage_common import cache_lock, cache_path, fetch_windows, read_cache, save_cache


CACHE = cache_path("codex")
CACHE_SECONDS = 50  # Coalesce monitors but refresh at Waybar's next 60s tick.
WINDOW_LABELS = {"weekly": "7일", "5h": "5시간"}


def load_cache():
    data = read_cache(CACHE, CACHE_SECONDS, CACHE_SECONDS)
    if not data or data.get("error"):
        return data
    windows = data.get("windows")
    if not isinstance(windows, list) or not windows:
        return None
    now = time.time()
    try:
        for window in windows:
            if (not isinstance(window["label"], str)
                    or type(window["remaining"]) not in (int, float)
                    or not 0 <= window["remaining"] <= 100):
                return None
            reset = window["resetsAt"]
            if reset is not None:
                datetime.fromtimestamp(reset)  # Reject invalid cached timestamps.
                if data["checked_at"] <= reset <= now:
                    return None  # It reset since we fetched. Check again now.
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    return data


def account_usage():
    with cache_lock(CACHE):
        data = load_cache()
        if data is not None:
            return data
        try:
            windows = fetch_windows("codex")
            data = {"windows": windows} if windows else {"error": True}
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, ImportError):
            data = {"error": True}
        data["checked_at"] = time.time()
        save_cache(CACHE, data)
        return data


def status(data):
    now = time.time()
    values, tooltips = [], []
    for window in data.get("windows", []):
        label = window["label"]
        label = escape(WINDOW_LABELS.get(label, label), quote=False)
        reset = window["resetsAt"]
        expired = reset is not None and reset <= now
        values.append("?" if expired else f"{window['remaining']:g}%")
        detail = "시각 확인 불가" if reset is None or expired else datetime.fromtimestamp(reset).strftime("%m/%d %H:%M")
        tooltips.append(f"{label} 한도 초기화: {detail}")
    return {
        "text": "codex " + ("/".join(values) or "?"),
        "tooltip": "\n".join(tooltips) or "초기화 시각 확인 불가",
    }


if __name__ == "__main__":
    print(json.dumps(status(account_usage()), ensure_ascii=False))
