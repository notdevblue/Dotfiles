"""Use the installed Usage collector and share per-provider caches across displays."""

import fcntl
import importlib.util
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


def fetch_windows(provider):
    source = Path.home() / ".local/share/yuru-theme/usage.py"
    spec = importlib.util.spec_from_file_location("yuru_usage", source)
    usage = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(usage)
    fetcher = usage.Fetcher()
    try:
        return fetcher.fetch(provider)["windows"]
    finally:
        fetcher.close()


def cache_path(provider):
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return root / "waybar" / f"{provider}-usage.json"


def read_cache(path, success_seconds, error_seconds):
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            return None
        ttl = error_seconds if data.get("error") else success_seconds
        age = time.time() - data["checked_at"]
        return data if 0 <= age < ttl else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_cache(path, data):
    temporary = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False)
        temporary.replace(path)
    except OSError:
        pass  # Quota display still works when the cache cannot be written.
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


@contextmanager
def cache_lock(path):
    # Waybar can launch the same module once per monitor.
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        yield
        return
    with os.fdopen(descriptor, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
