"""Early fallback: leave a subscription route before its allowance runs out.

An auth profile may name a local source that reports how much of its plan's
allowance is left in each window (for example Codex's five-hour and weekly
limits). When a profile sets ``min_remaining_percent`` and a window has less
left, route selection skips that route as if it were held and tries its
fallbacks. Readings that are missing, unreadable or older than ``max_age_hours``
never block a route. HalfWild only reads usage figures; it never opens a login
or calls a provider to get them.
"""

import glob
import json
import math
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

SOURCES = ("codex", "command")
SHORT_WINDOW_MINUTES = 24 * 60
DEFAULT_MAX_AGE_HOURS = 6
DEFAULT_REFRESH = {"codex": 60, "command": 300}
NAMED_WINDOWS = {"5h": 300, "daily": 1440, "weekly": 10080, "monthly": 43200}


class Window:
    __slots__ = ("name", "minutes", "remaining", "resets_at", "limit")

    def __init__(self, name, minutes, remaining, resets_at=0, limit=""):
        self.name, self.minutes, self.limit = name, minutes, limit
        self.remaining = max(0.0, min(100.0, float(remaining)))
        self.resets_at = float(resets_at or 0)


class Reading:
    def __init__(self, read_at, windows, source):
        self.read_at, self.windows, self.source = float(read_at), list(windows), source


def window_name(minutes):
    for name, m in NAMED_WINDOWS.items():
        if m == minutes:
            return name
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"


def window_minutes(value):
    """'5h', 'weekly', '90m', '7d' or a number of minutes."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value).strip().lower()
    if text in NAMED_WINDOWS:
        return NAMED_WINDOWS[text]
    units = {"m": 1, "h": 60, "d": 1440, "w": 10080}
    if text[-1:] in units and text[:-1].isdigit():
        return int(text[:-1]) * units[text[-1]]
    raise ValueError(f"unknown usage window {value!r}")


def _tail(path, max_bytes):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        lines = f.read().split(b"\n")
    return lines[1:] if size > max_bytes else lines


def codex_reading(homes, newest_files=4, max_bytes=2_000_000):
    """The newest ``rate_limits`` record Codex wrote into its session logs.

    Codex CLI logs the account's plan limits (``primary`` five-hour and
    ``secondary`` weekly windows, ``used_percent`` and ``resets_at``) on every
    turn. Only the tails of the most recently written session files are read."""
    files = []
    for pattern in homes:
        for home in glob.glob(os.path.expanduser(str(pattern))):
            for p in Path(home).glob("sessions/**/*.jsonl"):
                try:
                    files.append((p.stat().st_mtime, p))
                except OSError:
                    pass
    best = None
    for _, p in sorted(files, reverse=True)[:newest_files]:
        try:
            lines = _tail(p, max_bytes)
        except OSError:
            continue
        for raw in reversed(lines):
            if b'"rate_limits"' not in raw:
                continue
            try:
                record = json.loads(raw)
                limits = (record.get("payload") or {}).get("rate_limits") or {}
                at = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
            if limits.get("limit_id") not in (None, "codex"):
                continue
            if not (limits.get("primary") or limits.get("secondary")):
                continue
            if best is None or at > best[0]:
                best = (at, limits)
            break
    if best is None:
        return None
    at, limits = best
    windows = []
    for key in ("primary", "secondary"):
        w = limits.get(key)
        if not w:
            continue
        minutes = int(w.get("window_minutes") or 0)
        windows.append(Window(window_name(minutes), minutes, 100.0 - float(w.get("used_percent") or 0),
                              w.get("resets_at") or 0, "codex"))
    return Reading(at, windows, "codex session logs")


def command_reading(command, timeout=60, now=None):
    """Run an operator command that prints JSON:
    ``{"read_at": UNIX, "windows": [{"window": "weekly", "remaining_percent": 42, "resets_at": UNIX}]}``.
    ``read_at`` defaults to now; ``window`` may be a name (``5h``, ``weekly``) or minutes."""
    p = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"usage command exited {p.returncode}")
    doc = json.loads(p.stdout)
    windows = []
    for w in doc.get("windows") or []:
        minutes = window_minutes(w.get("minutes") or w.get("window"))
        remaining = w.get("remaining_percent")
        if remaining is None and w.get("used_percent") is not None:
            remaining = 100.0 - float(w["used_percent"])
        if remaining is None or not math.isfinite(float(remaining)):
            raise ValueError("usage window without remaining_percent")
        windows.append(Window(window_name(minutes), minutes, remaining, w.get("resets_at") or 0, w.get("limit") or ""))
    if not windows:
        raise ValueError("usage command reported no windows")
    return Reading(doc.get("read_at") or (now or time.time()), windows, "command")


def _percent(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise ValueError(f"{what} must be a number from 0 to 100")
    return float(value)


def validate(conf):
    """Reject malformed usage settings when the configuration loads."""
    for name, auth in conf.get("auth_profiles", {}).items():
        u = auth.get("usage")
        if u is None:
            continue
        if not isinstance(u, dict):
            raise ValueError(f"auth_profiles.{name}.usage must be a table")
        if u.get("source") not in SOURCES:
            raise ValueError(f"auth_profiles.{name}.usage.source must be one of {', '.join(SOURCES)}")
        if u["source"] == "command" and (
            not isinstance(u.get("command"), list) or not u["command"] or not all(isinstance(a, str) for a in u["command"])
        ):
            raise ValueError(f"auth_profiles.{name}.usage.command must be a list of strings")
        if "homes" in u and (not isinstance(u["homes"], list) or not all(isinstance(h, str) for h in u["homes"])):
            raise ValueError(f"auth_profiles.{name}.usage.homes must be a list of paths")
        for key in ("min_remaining_percent", "min_remaining_percent_short"):
            if key in u:
                _percent(u[key], f"auth_profiles.{name}.usage.{key}")
        for key in ("max_age_hours", "refresh_seconds", "timeout"):
            v = u.get(key)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < math.inf):
                raise ValueError(f"auth_profiles.{name}.usage.{key} must be a positive number")
    for name, profile in conf.get("profiles", {}).items():
        for key in ("min_remaining_percent", "min_remaining_percent_short"):
            if key in profile:
                _percent(profile[key], f"profiles.{name}.{key}")


def thresholds(conf, profile_name, auth_name):
    """(long-window %, short-window %) for a profile; profile settings override its login's."""
    u = conf.get("auth_profiles", {}).get(auth_name, {}).get("usage") or {}
    p = conf.get("profiles", {}).get(profile_name, {})
    long_ = p.get("min_remaining_percent", u.get("min_remaining_percent", 0)) or 0
    short = p.get("min_remaining_percent_short", u.get("min_remaining_percent_short", long_)) or 0
    return float(long_), float(short)


class Monitor:
    """Cached usage readings per auth profile, plus the low-allowance check used by route selection."""

    def __init__(self, clock=time.time, log=None, assume=None):
        self.clock = clock
        self.log = log
        self.cache = {}
        self.notes = {}
        # Operator what-if values for `halfwild usage --assume`: {(auth, window name): remaining %}.
        self.assume = dict(assume or {})

    def note(self, auth, state, message):
        """Log a reading's state once, when it changes."""
        if self.notes.get(auth) != state:
            self.notes[auth] = state
            if self.log and message:
                self.log(message)

    def reading(self, conf, auth_name, runtime=None):
        """(Reading or None, why it is unusable). Fetched at most every refresh_seconds."""
        reading, why, _ = self.fetch(conf, auth_name, runtime)
        return reading, why

    def fetch(self, conf, auth_name, runtime=None):
        """(Reading or None, why, kind) with kind "", "unconfigured", "missing", "error" or "stale"."""
        u = conf.get("auth_profiles", {}).get(auth_name, {}).get("usage")
        if not u:
            return None, "no usage source configured", "unconfigured"
        now = self.clock()
        key = json.dumps([u, (runtime or {}).get("profile"), ((runtime or {}).get("env") or {}).get("CODEX_HOME")],
                         sort_keys=True, default=str)
        hit = self.cache.get(auth_name)
        refresh = u.get("refresh_seconds", DEFAULT_REFRESH[u["source"]])
        if hit and hit[0] == key and now - hit[1] < refresh:
            reading, error, kind = hit[2:]
        else:
            reading, error, kind = None, "", "missing"
            try:
                if u["source"] == "codex":
                    homes = u.get("homes")
                    if not homes:
                        env_home = ((runtime or {}).get("env") or {}).get("CODEX_HOME")
                        base = (runtime or {}).get("profile") or conf.get("auth_profiles", {}).get(auth_name, {}).get("profile") or "~"
                        homes = [env_home or str(Path(base).expanduser() / ".codex")]
                    reading = codex_reading(homes)
                    if reading is None:
                        error = "no Codex rate_limits record found"
                else:
                    reading = command_reading(u["command"], u.get("timeout", 60), now)
            except Exception as exc:  # a broken source never blocks a route
                error, kind = f"{type(exc).__name__}: {str(exc)[:120]}", "error"
            self.cache[auth_name] = (key, now, reading, error, kind)
        if any(a == auth_name for a, _ in self.assume):
            reading = self.assumed(auth_name, reading, now)
            error = ""
        if reading is None:
            return None, error or "no reading", kind
        age = now - reading.read_at
        max_age = u.get("max_age_hours", DEFAULT_MAX_AGE_HOURS) * 3600
        if age > max_age:
            return None, f"reading is {age / 3600:.1f} h old (limit {max_age / 3600:g} h)", "stale"
        return reading, "", ""

    def assumed(self, auth_name, reading, now):
        windows = {w.name: w for w in (reading.windows if reading else [])}
        for (auth, name), remaining in self.assume.items():
            if auth != auth_name:
                continue
            minutes = window_minutes(name)
            old = windows.get(window_name(minutes))
            windows[window_name(minutes)] = Window(window_name(minutes), minutes, remaining,
                                                   old.resets_at if old else 0, old.limit if old else "")
        return Reading(now, windows.values(), "assumed")

    def current(self, reading, now):
        """Remaining percent per window; a window whose reset time has passed since the reading is unused."""
        for w in reading.windows:
            if w.resets_at and w.resets_at <= now:
                yield w, 100.0
            else:
                yield w, w.remaining

    def low(self, conf, profile_name, route, runtime=None, long_only=False):
        """A reason string when the route's login is under its threshold in any tracked window, else None."""
        auth = route["auth"]
        long_, short = thresholds(conf, profile_name, auth)
        if long_ <= 0 and short <= 0:
            return None
        reading, why, kind = self.fetch(conf, auth, runtime)
        u = conf.get("auth_profiles", {}).get(auth, {}).get("usage") or {}
        label = u.get("label") or auth
        if reading is None:
            self.note(auth, "unknown:" + kind, f"usage {auth}: {why}; its routes are not held back")
            return None
        now = self.clock()
        worst = None
        for w, remaining in self.current(reading, now):
            limit = short if w.minutes <= SHORT_WINDOW_MINUTES else long_
            if long_only and w.minutes <= SHORT_WINDOW_MINUTES:
                continue
            if limit > 0 and remaining < limit and (worst is None or remaining - limit < worst[1] - worst[2]):
                worst = (w, remaining, limit)
        if worst is None:
            self.note(auth, "ok", f"usage {auth}: {label} allowance above its thresholds"
                      if self.notes.get(auth, "").startswith("low") else "")
            return None
        w, remaining, limit = worst
        reason = f"{label} {w.name} allowance {remaining:.0f}% left (< {limit:g}%)"
        self.note(auth, f"low:{w.name}", f"usage {auth}: {reason}; its routes fall back")
        return reason

    def summary(self, conf, auth_name, runtime=None):
        """One line for doctor/usage output."""
        u = conf.get("auth_profiles", {}).get(auth_name, {}).get("usage") or {}
        reading, why = self.reading(conf, auth_name, runtime)
        groups = {}
        for name, profile in conf.get("profiles", {}).items():
            if profile.get("auth") == auth_name:
                long_, short = thresholds(conf, name, auth_name)
                if long_ or short:
                    groups.setdefault((long_, short), []).append(name)
        limits = "; ".join(f"{', '.join(names)} fall back under {lo:g}% (long windows) / {sh:g}% (24 h or less)"
                           for (lo, sh), names in groups.items()) or "no thresholds set (reading only)"
        if reading is None:
            return False, f"{u.get('source')}: {why}; routes not held back; {limits}"
        now = self.clock()
        parts = []
        for w, remaining in self.current(reading, now):
            reset = (" resets " + time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(w.resets_at))) if w.resets_at > now else ""
            parts.append(f"{w.name}{' ' + w.limit if w.limit and w.limit != 'codex' else ''} {remaining:.0f}% left{reset}")
        age = max(0.0, now - reading.read_at)
        return True, f"{reading.source}, read {age / 60:.0f} min ago: " + ", ".join(parts) + f"; {limits}"
