#!/usr/bin/env python3
"""Show Grok subscription quota using CLI auth, without model requests.

The billing route is undocumented. Reject unexpected responses rather than
inventing a quota. Only percentages and timestamps go into the local cache.
Grok owns credential refresh and writes its own auth file under its own lock.
"""

import json
import math
import os
import selectors
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from usage_common import cache_lock, cache_path, fetch_windows, read_cache, save_cache


AUTH = Path.home() / ".grok/auth.json"
CACHE = cache_path("grok")
BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
CACHE_SECONDS = 180
ERROR_SECONDS = 60
REFRESH_TIMEOUT = 20
REFRESH_EXIT_TIMEOUT = 3


class Unavailable(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the bearer token to another URL.
        return None


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timestamp has no timezone")
    return dt.timestamp()


def auth_revision():
    try:
        return AUTH.stat().st_mtime_ns
    except OSError:
        return None


def credential():
    try:
        entries = json.loads(AUTH.read_text())
        candidates = [
            value for key, value in entries.items()
            if key.startswith("https://auth.x.ai::")
            and isinstance(value, dict)
            and value.get("auth_mode") == "oidc"
            and isinstance(value.get("key"), str)
            and value["key"]
        ]
    except (OSError, ValueError, AttributeError):
        raise Unavailable("Grok 로그인 정보를 읽을 수 없습니다. grok login을 실행하세요.") from None
    if len(candidates) != 1:
        raise Unavailable("Grok 로그인 계정을 확인할 수 없습니다. grok login을 실행하세요.")
    return candidates[0]


def wait_for_initialize(process):
    deadline = time.monotonic() + REFRESH_TIMEOUT
    pending = b""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise TimeoutError("Grok initialize timed out")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError("Grok exited before initialize completed")
            pending += chunk
            if len(pending) > 1024 * 1024:
                raise ValueError("Grok initialize response too large")
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                response = json.loads(line)
                if not isinstance(response, dict):
                    raise ValueError("Invalid Grok response")
                if response.get("id") != 1:
                    continue  # Agent notifications can precede the response.
                if "error" in response or not isinstance(response.get("result"), dict):
                    raise ValueError("Grok initialize failed")
                return


def refresh_auth():
    grok = str(Path.home() / ".local/bin/grok")
    if not Path(grok).is_file():
        grok = shutil.which("grok")
    if not grok:
        raise Unavailable("Grok CLI를 찾을 수 없어 인증을 갱신할 수 없습니다.")
    # Keep stdin open until initialize finishes: EOF cancels in-flight OIDC
    # refresh. No session/new, prompt, tools, or model request is sent.
    message = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "waybar-usage", "version": "1"},
        },
    }
    process = None
    try:
        process = subprocess.Popen(
            [grok, "agent", "--no-leader", "stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd="/tmp", start_new_session=True,
        )
        process.stdin.write((json.dumps(message) + "\n").encode())
        process.stdin.flush()
        wait_for_initialize(process)
        auth = credential()
        if timestamp(auth.get("expires_at")) <= time.time():
            raise ValueError("Grok credential is still expired")
        return auth
    except (OSError, ValueError):
        raise Unavailable("Grok 인증 갱신 실패. grok login을 실행하세요.") from None
    finally:
        if process is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=REFRESH_EXIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
            finally:
                # Reap the agent and any helpers it left in its process group.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                process.stdout.close()


def request_billing(token):
    request = urllib.request.Request(BILLING_URL, headers={
        "Authorization": "Bearer " + token,
        "X-XAI-Token-Auth": "xai-grok-cli",
        "Accept": "application/json",
    })
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=12) as response:
        return json.load(response)


def parse_billing(data):
    try:
        config = data["config"]
        used = config["creditUsagePercent"]
        period = config["currentPeriod"]
        if (type(used) not in (int, float) or not math.isfinite(used)
                or not 0 <= used <= 100
                or period.get("type") != "USAGE_PERIOD_TYPE_WEEKLY"):
            raise ValueError("Unexpected quota")
        reset = timestamp(period.get("end") or config.get("billingPeriodEnd"))
        if reset <= time.time():
            raise ValueError("Expired quota")
        return {"remaining": 100 - used, "resets_at": reset}
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise Unavailable("Grok 한도 응답 형식이 바뀌었거나 초기화 반영을 기다리는 중입니다.") from None


def codexbar_percent():
    # Reuse Usage's validated provider fallback and bounded process cleanup.
    # A missing proxy percentage alone must never be interpreted as zero.
    try:
        windows = fetch_windows("grok")
        if len(windows) != 1 or not windows[0]["resetsAt"] or windows[0]["resetsAt"] <= time.time():
            raise ValueError("No current quota")
        return 100 - windows[0]["remaining"]
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ImportError):
        raise Unavailable("Grok 사용량 보완 조회 실패. CodexBar·Usage 설치와 로그인을 확인하세요.") from None


def fetch_quota():
    auth = credential()
    refreshed = False
    try:
        expires = timestamp(auth.get("expires_at"))
    except ValueError:
        expires = 0
    if expires <= time.time() + 300:
        auth = refresh_auth()
        refreshed = True
    try:
        try:
            data = request_billing(auth["key"])
        except urllib.error.HTTPError as error:
            if error.code != 401 or refreshed:
                raise
            auth = refresh_auth()
            data = request_billing(auth["key"])
        config = data.get("config") if isinstance(data, dict) else None
        if isinstance(config, dict) and "creditUsagePercent" not in config:
            data = dict(data, config=dict(config, creditUsagePercent=codexbar_percent()))
        return parse_billing(data)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            raise Unavailable("Grok 인증 만료 또는 접근 거부. grok login을 실행하세요.") from None
        raise Unavailable(f"Grok 사용량 조회 실패 (HTTP {error.code}).") from None
    except (OSError, ValueError):
        raise Unavailable("Grok 사용량 조회 실패. 네트워크 또는 서버 응답을 확인하세요.") from None


def load_cache():
    data = read_cache(CACHE, CACHE_SECONDS, ERROR_SECONDS)
    if data is None or data.get("auth_revision") != auth_revision():
        return None
    try:
        if not data.get("error"):
            remaining = data["remaining"]
            reset = data["resets_at"]
            if (type(remaining) not in (int, float) or not math.isfinite(remaining)
                    or not 0 <= remaining <= 100
                    or type(reset) not in (int, float) or not math.isfinite(reset)
                    or reset <= time.time()):
                return None
        return data
    except (KeyError, TypeError):
        return None


def local_time(value):
    return datetime.fromtimestamp(value, timezone.utc).astimezone().strftime("%m/%d %H:%M")


def status():
    data = load_cache()
    if data is None:
        try:
            data = fetch_quota()
        except Unavailable as error:
            data = {"error": str(error)}
        data.update(checked_at=time.time(), auth_revision=auth_revision())
        save_cache(CACHE, data)
    if data.get("error"):
        return {
            "text": "grok ?", "class": "unavailable",
            "tooltip": "초기화 시각 확인 불가",
        }
    return {
        "text": f"grok {data['remaining']:g}%",
        "tooltip": "초기화: " + local_time(data["resets_at"]),
    }


if __name__ == "__main__":
    with cache_lock(CACHE):
        print(json.dumps(status(), ensure_ascii=False))
