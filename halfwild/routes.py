"""Operator-owned route selection. Tracker labels contain names only."""

import hashlib
import json
import math
import time


USAGE_LIMIT = "provider usage limit"
RESUME_WAIT_SECONDS = 30 * 60


class Unavailable(ValueError):
    pass


class Rejected(RuntimeError):
    """The CLI reported a definitive route rejection before useful model output."""

    def __init__(self, reason, delay=None, account_limit=False):
        super().__init__(reason)
        self.delay = delay
        self.account_limit = account_limit


def apply_overrides(config, route):
    """A profile may replace its agent's ``args`` or ``timeout``, add ``env`` and
    remove variables with ``unset_env``, for example a consultant profile without
    the worker's push credentials or a deep-reasoning profile with a longer turn
    deadline. HalfWild passes these through; it enforces nothing."""
    if "args" in route:
        if not isinstance(route["args"], list) or not all(isinstance(a, str) for a in route["args"]):
            raise Unavailable("profile args must be a list of strings")
        config["args"] = list(route["args"])
    if "timeout" in route:
        timeout = route["timeout"]
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise Unavailable("profile timeout must be a positive number")
        config["timeout"] = timeout
    unset = route.get("unset_env", [])
    if not isinstance(unset, list) or not all(isinstance(n, str) for n in unset):
        raise Unavailable("profile unset_env must be a list of names")
    env = {k: v for k, v in config.get("env", {}).items() if k not in unset}
    env.update(route.get("env", {}))
    config["env"] = env
    if unset:
        config["unset_env"] = sorted(set(unset) - set(route.get("env", {})))


def definition(conf, alias, legacy=False):
    profiles = conf.get("profiles", {})
    if alias in profiles and not legacy:
        route = profiles[alias]
        adapter = route["adapter"]
        runtime = conf["agents"][adapter]
        auth_config = conf["auth_profiles"][route["auth"]]
        config = dict(runtime, profile=auth_config["profile"], named_route=True)
        apply_overrides(config, route)
        if auth_config.get("exclusive") is True or auth_config.get("persist_claude_login") is True:
            # One turn at a time for CLIs that rotate a profile's refresh token.
            config["exclusive_profile"] = True
        method = auth_config.get("method", "subscription")
        if method not in ("subscription", "api"):
            raise Unavailable("unknown authentication method")
        if method == "subscription" and any(
            k.endswith(("_API_KEY", "_AUTH_TOKEN"))
            or k in ("AWS_ACCESS_KEY_ID", "GOOGLE_APPLICATION_CREDENTIALS")
            for k in config.get("env", {})
        ):
            raise Unavailable(
                "subscription profile has incompatible credential environment"
            )
        model = route["model"]
        auth = route["auth"]
    else:
        adapter = alias
        config = conf.get("agents", {}).get(adapter, {})
        if not config:
            raise Unavailable("unconfigured or ambiguous agent")
        model = config.get("model", "")
        auth = "legacy:" + adapter
        method = "operator-profile"
    identity = [adapter, model, auth, method, config]
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    auth_key = (
        "auth:"
        + hashlib.sha256(json.dumps([auth, config.get("profile")]).encode()).hexdigest()
    )
    tuning = profiles.get(alias, {}) if alias in profiles and not legacy else config
    return dict(
        route=alias,
        agent=adapter,
        model=model,
        reasoning=tuning.get("reasoning"),
        fast=bool(tuning.get("fast", False)),
        auth=auth,
        method=method,
        key=key,
        auth_key=auth_key,
    ), config


def select(conf, project, labels, db, *, consultant=None, pinned=None, exhausted=(), usage=None,
           resume=False, subscription_only=False):
    """Choose the route for an issue's next turn: its selected profile, or the first
    permitted fallback that is not held. With a ``usage`` monitor, a route whose
    login has less allowance left than the profile's ``min_remaining_percent`` is
    skipped like a held one. Only idle workers eligible to resume may plan a
    switch away from a pinned conversation."""
    profiles = conf.get("profiles", {})
    enabled = project.get("enabled_profiles", [])
    selections = [v for v in labels if v.startswith(("profile:", "agent:"))]
    if consultant:
        alias = consultant
    elif pinned:
        alias = pinned["route"]
    elif len(selections) > 1:
        raise Unavailable("conflicting agent or model profile selections")
    elif selections:
        label, alias = selections[0].split(":", 1)
        if enabled and label == "agent":
            matches = [
                p for p in enabled if profiles.get(p, {}).get("adapter") == alias
            ]
            if len(matches) != 1:
                raise Unavailable("agent label requires one enabled matching profile")
            alias = matches[0]
        if label == "profile" and alias not in enabled:
            raise Unavailable("profile is not enabled for this project")
    else:
        alias = (
            project.get("default_profile")
            or project.get("agent")
            or conf.get("default_profile", "codex")
        )
    legacy = (
        bool(pinned.get("legacy"))
        if pinned
        else (
            not enabled
            and not consultant
            and not project.get("default_profile")
            and (
                bool(selections and selections[0].startswith("agent:"))
                or "agent" in project
                or not conf.get("default_profile")
            )
            and alias in conf.get("agents", {})
        )
    )
    if (
        not legacy
        and (enabled or alias in profiles or consultant)
        and alias not in enabled
    ):
        raise Unavailable("route is not enabled for this project")
    candidates = [alias]
    strict = "halfwild:fallback:off" in labels
    if strict and pinned and pinned.get("primary", alias) != alias:
        raise Unavailable("fallback disabled: pinned fallback needs reroute")
    if not pinned and not legacy and not strict:
        candidates.extend(profiles.get(alias, {}).get("fallbacks", []))
    reasons = []
    for name in dict.fromkeys(candidates):
        if name != alias and name not in enabled:
            continue
        if not legacy and name not in profiles:
            reasons.append(f"{name}: missing named profile")
            continue
        try:
            route, runtime = definition(conf, name, legacy=legacy)
        except (KeyError, Unavailable) as exc:
            reasons.append(f"{name}: unavailable configuration ({exc})")
            continue
        if subscription_only and route["method"] != "subscription":
            reasons.append(f"{name}: subscription required")
            continue
        if route["key"] in exhausted:
            reasons.append(f"{name}: consultation attempts exhausted at this level")
            continue
        if (
            name != alias
            and route["method"] == "api"
            and project.get("allow_api_fallback") is not True
        ):
            reasons.append(f"{name}: billable fallback disabled")
            continue
        if pinned and not consultant and pinned["key"] != route["key"]:
            raise Unavailable(
                "accepted worker route changed; restore its original configuration"
            )
        now = time.time()
        held = db.execute(
            "select reason,until from route_holds where key in (?,?) and (until is null or until>?) order by until limit 1",
            (route["key"], route["auth_key"], now),
        ).fetchone()
        if pinned and resume and not strict and route["method"] == "subscription":
            # Reuse the ordinary hold lookup. A confirmed limit takes precedence
            # over early fallback, including when the reset is close.
            reason = None
            if held:
                if held[0] == USAGE_LIMIT and held[1] is not None and held[1] > now + RESUME_WAIT_SECONDS:
                    reason = USAGE_LIMIT
            elif usage is not None:
                reason = usage.low(conf, name, route, runtime, long_only=True)
            if reason:
                try:
                    # One ordinary, unpinned selection using the issue's original
                    # preferences. This also skips siblings on a held login.
                    wanted = select(conf, project, labels, db, usage=usage, subscription_only=True)
                except Unavailable:
                    pass  # keep the conversation and the original hold, if any
                else:
                    if wanted["key"] != route["key"]:
                        return dict(wanted, handoff=(name, reason))
        if not held:
            low = None
            if usage is not None and (not pinned or strict) and not legacy:
                low = usage.low(conf, name, route, runtime)
            if not low:
                chosen = dict(route, primary=alias, legacy=legacy)
                if reasons:
                    chosen["note"] = "fallback: " + ", ".join(reasons)
                return chosen
            reasons.append(f"{name}: {low}")
            continue
        reasons.append(
            f"{name}: {held['reason']}"
            + (
                " until " + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(held["until"]))
                if held["until"]
                else "; correct route or release hold"
            )
        )
    raise Unavailable("waiting for route: " + ", ".join(reasons))
