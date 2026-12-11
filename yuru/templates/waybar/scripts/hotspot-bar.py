#!/usr/bin/env python3
"""Waybar label for the han access point, shown like the light module.

Click and right-click toggle it. The label is `hotspot on` or `hotspot off`.
"""
import json
import os
import subprocess
import sys
from pathlib import Path


def run(argv):
    env = os.environ.copy()
    local = str(Path.home() / ".local" / "bin")
    parts = [part for part in env.get("PATH", "").split(":") if part]
    if local not in parts:
        env["PATH"] = ":".join([local, *parts])
    return subprocess.run(argv, check=False, capture_output=True, text=True, env=env)


def hotspot_state():
    completed = run(["hotspot", "status"])
    text = completed.stdout.strip()
    if completed.returncode != 0 or text not in {"on", "off"}:
        return None
    return text


def payload(state):
    if state == "on":
        return {"text": "hotspot on", "class": "on"}
    if state == "off":
        return {"text": "hotspot off", "class": "off"}
    return {"text": "hotspot —", "class": "unavailable"}


def notify():
    run(["pkill", "-RTMIN+8", "-x", "waybar"])


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["toggle"]:
        state = hotspot_state()
        if state is None:
            return 1
        completed = run(["hotspot", "off" if state == "on" else "on"])
        if completed.returncode != 0:
            return completed.returncode or 1
        notify()
        return 0
    if argv:
        print("usage: hotspot-bar.py [toggle]", file=sys.stderr)
        return 2
    json.dump(payload(hotspot_state()), sys.stdout, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
