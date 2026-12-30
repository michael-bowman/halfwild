"""Opt-in project policy. No tracker calls or model requests in admission."""
from collections import Counter
import json
import re
import time

AGE = 90 * 60
NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
ISOLATED = {"prepare", "verify", "snapshot"}


def configure(project):
    if type(project.get("staged_dispatch", False)) is not bool:
        raise ValueError("staged_dispatch must be a boolean")
    recipes = project.get("snapshots", {})
    if not isinstance(recipes, dict):
        raise ValueError("snapshots must be a table")
    for name, r in recipes.items():
        if not (NAME.fullmatch(name) and isinstance(r, dict)
                and type(r.get("issue")) is int and r["issue"] > 0
                and all(isinstance(r.get(k), str) and r[k].startswith("/") for k in ("script", "input"))
                and all(isinstance(r.get(k), str) and re.fullmatch("[0-9a-f]{64}", r[k])
                        for k in ("script_sha256", "input_sha256"))):
            raise ValueError("snapshot needs a name, issue, absolute paths and both SHA-256 digests")


def field(labels, prefix):
    found = [v[len(prefix):] for v in labels if v.startswith(prefix)]
    if len(found) > 1 or (found and not NAME.fullmatch(found[0])):
        raise ValueError("invalid or conflicting " + prefix + " labels")
    return found[0] if found else ""


def classify(db, project, settings, spec, current):
    """Only explicit routine releases may coexist with a pinned, offline process."""
    labels = spec["labels"]
    lane = field(labels, "halfwild:lane:")
    recipe = field(labels, "halfwild:snapshot:")
    flags = set(labels) & {"halfwild:release", "halfwild:urgent", "halfwild:verify"}
    parallel = "halfwild:parallel" in labels
    if len(flags) > 1 or (flags and (("halfwild:verify" in flags) != parallel)):
        raise ValueError("verify requires parallel; urgent and release must each run alone")
    stage = next(iter(flags)).split(":")[1] if flags else ("prepare" if parallel else "exclusive")
    if recipe:
        r = settings.get("snapshots", {}).get(recipe)
        if not r or r["issue"] != spec["number"]:
            raise ValueError("snapshot not configured for this issue")
        done = db.execute(
            "select 1 from dispatches where project=? and issue=? and receipt=? limit 1",
            (project, spec["number"], recipe),
        ).fetchone()
        if not done:
            if not parallel or flags:
                raise ValueError("snapshot needs a parallel preparation turn")
            stage = "snapshot"
            spec["snapshot"] = recipe
    previous = json.loads(current["spec"]) if current and current["phase"] == "queued" else {}
    ready = previous.get("ready_since") if previous.get("stage") == stage else None
    spec.update(stage=stage, lane=lane, ready_since=ready or time.time(),
                measurement="halfwild:measurement" in labels)


def choose(db, project, waiting, active, cap, now):
    """One candidate per project. Both directions of the compatibility check
    use immutable reservation specs. Unknown or older runs drain before overlap.
    """
    if len(active) >= cap:
        return None
    modes = [s.get("stage") for s in active]
    if any(m not in ISOLATED | {"release"} for m in modes):
        return None
    counts = Counter(s.get("lane") for s in active)
    tasks = [(r, json.loads(r["spec"])) for r in waiting]

    def order(pair):
        row, s = pair
        since = s["ready_since"]
        # Age within the project, never across project caps or hard gates.
        if now - since >= AGE:
            return (-1, 0, since, row["issue"])
        return (s["priority"], counts[s["lane"]] if s["lane"] else 1, since, row["issue"])

    tasks.sort(key=order)
    urgent = [r for r, s in tasks if s["stage"] == "urgent"]
    if urgent:
        return None if active else urgent[0]
    writers = [(r, s) for r, s in tasks if s["stage"] not in ISOLATED]
    readers = [(r, s) for r, s in tasks if s["stage"] in ISOLATED]
    frozen = next((r for r, s in readers if s["stage"] == "snapshot"), None)
    if "release" in modes:
        return frozen
    if writers:
        # After a writer, fill one parallel wave. Once a member finishes,
        # let the rest drain so a constant supply of readers cannot starve it.
        recent = db.execute(
            "select stage,run from dispatches where project=? and stage!='snapshot' "
            "order by rowid desc limit ?", (project, cap)
        ).fetchall()
        wave = []
        for mode, rid in recent:
            if mode not in ISOLATED:
                break
            wave.append(rid)
        first = writers[0]
        live = {s.get("dispatch_id") for s in active}
        allow_wave = readers and len(wave) < len(recent) and all(r in live for r in wave)
        if not allow_wave:
            if not active or (first[1]["stage"] == "release" and set(modes) == {"snapshot"}):
                return first[0]
            return None
    return readers[0][0] if readers else None
