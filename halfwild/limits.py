"""Per-issue scheduling labels. They never change a profile or a login."""

import math
import re

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
KEYS = ("timeout", "turns", "runtime", "warning", "fallback")


def parse(labels):
    """Reject ambiguous controls before choosing a route. Ignore unrelated labels."""
    result = {}
    for prefix in ("reasoning:", "fast:", "consultant:"):
        if sum(label.startswith(prefix) for label in labels) > 1:
            raise ValueError(f"conflicting {prefix[:-1]} labels")
    if sum(label.startswith(("profile:", "agent:")) for label in labels) > 1:
        raise ValueError("conflicting agent or model profile selections")
    for label in labels:
        if label.startswith("fast:") and label not in ("fast:on", "fast:off"):
            raise ValueError("fast must be on or off")
        head, _, rest = label.partition(":")
        key, _, value = rest.partition(":")
        if head.lower() != "halfwild" or key.lower() not in KEYS:
            continue
        if head != "halfwild" or key not in KEYS:
            raise ValueError("execution labels must be lowercase")
        if key in result:
            raise ValueError(f"conflicting halfwild:{key} labels")
        if key == "turns":
            if not re.fullmatch(r"[1-9][0-9]?", value) or int(value) > 50:
                raise ValueError("halfwild:turns must be 1 to 50")
            result[key] = int(value)
        elif key == "fallback":
            if value not in ("on", "off"):
                raise ValueError("halfwild:fallback must be on or off")
            result[key] = value == "on"
        else:
            match = re.fullmatch(r"([1-9][0-9]{0,6})([smhd])", value)
            if not match or int(match[1]) * UNITS[match[2]] > 30 * 86400:
                raise ValueError(f"halfwild:{key} needs a positive duration up to 30d (s, m, h, d)")
            result[key] = int(match[1]) * UNITS[match[2]]
    return result


def resolve(overrides, project, config):
    timeout = overrides.get("timeout", config.get("timeout", 3600))
    warning = overrides.get("warning", min(300, timeout * 0.1))
    if warning >= timeout:
        raise ValueError("halfwild:warning must be shorter than the turn timeout")
    return dict(timeout=timeout, warning=warning, turns=overrides.get("turns", project.get("max_turns", 5)),
                turn_scope="issue" if "turns" in overrides else "consecutive",
                runtime=overrides.get("runtime"), fallback=overrides.get("fallback", True))


def allocation(policy, used):
    """A shortened last turn still gets working time before the stop file."""
    timeout = policy["timeout"]
    if policy["runtime"] is not None:
        timeout = min(timeout, max(0, policy["runtime"] - used))
    return timeout, warning(policy, timeout)


def warning(policy, timeout):
    return policy["warning"] if policy["warning"] < timeout else timeout * 0.1


def duration(seconds):
    if seconds is None:
        return "-"
    seconds = math.ceil(seconds)
    for unit, scale in reversed(UNITS.items()):
        if seconds >= scale and seconds % scale == 0:
            return f"{seconds // scale}{unit}"
    return f"{seconds}s"


def summary(row):
    policy = row.get("limits")
    if not policy:
        return ""
    cap = policy["runtime"]
    parts = [duration(row["effective_timeout"]), f"turns={row['turns_remaining']}/{policy['turns']}"]
    if row.get("turn_remaining_seconds") is not None:
        parts.append("left=" + duration(row["turn_remaining_seconds"]))
    if cap is not None:
        parts.append("runtime=" + duration(row["runtime_remaining_seconds"]) + "/" + duration(cap))
    parts.append("warn=" + duration(row["effective_warning"]))
    if not policy["fallback"]:
        parts.append("fallback=off")
    return " ".join(parts)
