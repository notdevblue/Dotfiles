#!/usr/bin/env python3
"""Show the Grok plan limit from `grok usage`, without a model request.

Unified Grok logins are not the old xAI billing credential. Read the plan
limit the CLI already reports and reject unexpected output instead of
inventing a quota. Only the percentage and reset time go into the local cache.
"""

import json
import math
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from usage_common import cache_lock, cache_path, read_cache, save_cache


AUTH = Path.home() / ".grok/auth.json"
CACHE = cache_path("grok")
CACHE_VERSION = 2
CACHE_SECONDS = 180
ERROR_SECONDS = 60
QUERY_TIMEOUT = 20


class Unavailable(Exception):
    pass


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamp has no timezone")
    return parsed.timestamp()


def auth_revision():
    try:
        return AUTH.stat().st_mtime_ns
    except OSError:
        return None


def grok_executable():
    candidate = Path.home() / ".local/bin/grok"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    found = shutil.which("grok")
    if not found:
        raise Unavailable("Grok CLI를 찾을 수 없습니다.")
    return found


def parse_usage(data):
    try:
        used = data["usedPercent"]
        if (data.get("status") != "ok" or data.get("partialFailure")
                or data.get("period") != "weekly"
                or isinstance(used, bool) or type(used) not in (int, float)
                or not math.isfinite(used) or not 0 <= used <= 100):
            raise ValueError("Unexpected quota")
        reset = timestamp(data.get("resetsAt"))
        if reset <= time.time():
            raise ValueError("Expired quota")
        return {"remaining": 100 - used, "resets_at": reset}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise Unavailable("Grok 한도 응답 형식이 바뀌었거나 초기화 반영을 기다리는 중입니다.") from None


def query_usage():
    # The CLI reads the signed-in plan from its own background service.
    # No session, prompt, or model request is sent, and auth.json is not written here.
    process = subprocess.Popen(
        [grok_executable(), "usage", "--json"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        cwd="/tmp", start_new_session=True, text=True,
    )
    try:
        stdout, _ = process.communicate(timeout=QUERY_TIMEOUT)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        raise Unavailable("Grok 사용량 조회 시간 초과.") from None
    if process.returncode != 0:
        raise Unavailable("Grok 사용량 조회 실패. grok login을 확인하세요.")
    try:
        payload = json.loads(stdout)
    except ValueError:
        raise Unavailable("Grok 한도 응답 형식이 바뀌었거나 초기화 반영을 기다리는 중입니다.") from None
    return parse_usage(payload)


def fetch_quota():
    return query_usage()


def load_cache():
    data = read_cache(CACHE, CACHE_SECONDS, ERROR_SECONDS)
    if (data is None or data.get("version") != CACHE_VERSION
            or data.get("auth_revision") != auth_revision()):
        return None
    try:
        if not data.get("error"):
            remaining = data["remaining"]
            reset = data["resets_at"]
            if (isinstance(remaining, bool) or type(remaining) not in (int, float)
                    or not math.isfinite(remaining) or not 0 <= remaining <= 100
                    or isinstance(reset, bool) or type(reset) not in (int, float)
                    or not math.isfinite(reset) or reset <= time.time()):
                return None
        return data
    except (KeyError, TypeError):
        return None


def local_time(value):
    return datetime.fromtimestamp(value, timezone.utc).astimezone().strftime("%m/%d %H:%M")


def percent_text(remaining):
    text = f"{remaining:.1f}"
    return text[:-2] if text.endswith(".0") else text


def status():
    data = load_cache()
    if data is None:
        try:
            data = fetch_quota()
        except Unavailable as error:
            data = {"error": str(error)}
        data.update(version=CACHE_VERSION, checked_at=time.time(), auth_revision=auth_revision())
        save_cache(CACHE, data)
    if data.get("error"):
        return {
            "text": "grok ?", "class": "unavailable",
            "tooltip": "초기화 시각 확인 불가",
        }
    return {
        "text": f"grok {percent_text(data['remaining'])}%",
        "tooltip": "초기화: " + local_time(data["resets_at"]),
    }


if __name__ == "__main__":
    with cache_lock(CACHE):
        print(json.dumps(status(), ensure_ascii=False))
