"""Automatic UI settling with native idle signals, adaptive polling, and volatile-widget quarantine."""

from __future__ import annotations

import re
import sys
import time

from semantics import is_actionable, match_node, build_index, unified_label
from snapshot_engine import clean_text


_TIMER_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")
_ALWAYS_VOLATILE_ROLES = frozenset({"progress", "activity_indicator"})
_STATUS_BAR_PACKAGES = frozenset({"com.android.systemui"})

SETTLE_PRESETS = {
    "off": {"enabled": False, "quiet_ms": 0, "timeout_ms": 0, "min_polls": 0},
    "fast": {"enabled": True, "quiet_ms": 200, "timeout_ms": 6500, "min_polls": 2},
    "normal": {"enabled": True, "quiet_ms": 350, "timeout_ms": 10000, "min_polls": 2},
    "strict": {"enabled": True, "quiet_ms": 500, "timeout_ms": 14000, "min_polls": 2},
    "target": {"enabled": True, "quiet_ms": 150, "timeout_ms": 6500, "min_polls": 2},
}


_RELATIONAL_SELECTOR_KEYS = frozenset({
    "ancestor", "within", "has_child", "has_descendant", "near", "left_of", "right_of", "above", "below",
})


def _selector_needs_index(selector: dict | None) -> bool:
    if not isinstance(selector, dict):
        return False
    for k in selector:
        if k in _RELATIONAL_SELECTOR_KEYS:
            return True
    for key in ("all", "any"):
        sub = selector.get(key)
        if isinstance(sub, list) and any(_selector_needs_index(item) for item in sub):
            return True
    sub_not = selector.get("not")
    if isinstance(sub_not, dict) and _selector_needs_index(sub_not):
        return True
    return False


def _is_inherently_volatile(node: dict, _label: str | None = None) -> bool:
    role = (node.get("role") or "").lower()
    if role in _ALWAYS_VOLATILE_ROLES:
        return True
    if node.get("owner_app") in _STATUS_BAR_PACKAGES:
        return True
    lbl = clean_text(unified_label(node.get("label"), node.get("name"), node.get("text"))) if _label is None else _label
    if lbl and _TIMER_RE.search(lbl) and len(lbl) <= 16:
        return True
    return False


def _node_stability_fp(node: dict, _label: str | None = None) -> tuple:
    """Quantized stability fingerprint for a visible node (tolerance ±2px)."""
    b = node.get("bounds")
    q = None
    if isinstance(b, dict) and b:
        x = b.get("x", 0)
        y = b.get("y", 0)
        w = b.get("width", 0)
        h = b.get("height", 0)
        if (
            type(x) in (int, float) and type(y) in (int, float)
            and type(w) in (int, float) and type(h) in (int, float)
            and -sys.float_info.max <= x <= sys.float_info.max
            and -sys.float_info.max <= y <= sys.float_info.max
            and 0 < w <= sys.float_info.max
            and 0 < h <= sys.float_info.max
        ):
            q = (round(x / 2), round(y / 2), round(w / 2), round(h / 2))
    props = node.get("properties") or {}
    lbl = clean_text(unified_label(node.get("label"), node.get("name"), node.get("text"))) if _label is None else _label
    raw_val = node.get("value")
    return (
        node.get("role") or "view",
        lbl,
        clean_text(str(raw_val)) if raw_val is not None else "",
        node.get("enabled", True),
        props.get("checked"),
        props.get("selected"),
        props.get("focused"),
        bool(node.get("occluded", False)),
        q,
    )


def _node_identity_key(node: dict, idx: int = 0) -> str:
    aid = clean_text(node.get("accessibility_id") or node.get("resource_id") or "")
    role = node.get("role") or "view"
    if aid:
        return f"aid:{role}:{aid}"
    # Omit global list index so inserting/removing an unrelated dynamic toast or banner
    # does not shift every downstream key and defeat volatile-widget quarantine;
    # `_tree_map` disambiguates same-(window, parent, role) siblings via `#occurrence`.
    return f"pos:{node.get('window_id', '')}:{role}:{node.get('parent_id', '')}"


def _tree_map(snapshot: dict, ignore_keys: set[str]) -> dict[str, tuple]:
    out = {}
    occurrences = {}
    for idx, n in enumerate(snapshot.get("nodes") or ()):
        if not n.get("visible", True):
            continue
        role = (n.get("role") or "").lower()
        if role in _ALWAYS_VOLATILE_ROLES or n.get("owner_app") in _STATUS_BAR_PACKAGES:
            continue
        lbl = clean_text(unified_label(n.get("label"), n.get("name"), n.get("text")))
        if lbl and len(lbl) <= 16 and _TIMER_RE.search(lbl):
            continue
        key = _node_identity_key(n, idx)
        occurrence = occurrences.get(key, 0)
        occurrences[key] = occurrence + 1
        if occurrence:
            key = f"{key}#{occurrence}"
        if key in ignore_keys:
            continue
        out[key] = _node_stability_fp(n, _label=lbl)
    return out


def settle_ui(
    capture_fn,
    *,
    mode: str = "normal",
    quiet_ms: int | None = None,
    timeout_ms: int | None = None,
    target_selector: dict | None = None,
    viewport: tuple[int, int] | None = None,
    native_status_fn=None,
    visual_sample_fn=None,
    check_live_fn=None,
    baseline_snapshot: dict | None = None,
    after_action_at: float | None = None,
) -> dict:
    """Wait until UI stabilizes using native event idle + adaptive tree stability + volatile-widget quarantine."""
    preset = SETTLE_PRESETS.get(mode, SETTLE_PRESETS["normal"])
    if not preset["enabled"]:
        snap = capture_fn()
        return {
            "settled": True,
            "mode": "off",
            "reason": "disabled",
            "waited_ms": 0.0,
            "polls": 1,
            "ignored_volatile_nodes": [],
            "snapshot": snap,
        }

    req_quiet = int(quiet_ms if quiet_ms is not None else preset["quiet_ms"])
    req_timeout = int(timeout_ms if timeout_ms is not None else preset["timeout_ms"])
    min_polls = preset["min_polls"]

    started = time.monotonic()
    deadline = started + max(0.05, req_timeout / 1000.0)
    target_mode = (mode == "target" and bool(target_selector))

    # Phase 1: Fast native event-sequence idle wait (e.g. Android AccessibilityDaemon event_seq).
    # Skip Phase 1 in target mode so target_selector is always evaluated.
    if native_status_fn is not None and not target_mode:
        native_cap = min(deadline, started + min(req_quiet * 2.5, 1200) / 1000.0)

        def read_status():
            try:
                return native_status_fn()
            except Exception:
                return None

        st0 = read_status()
        if isinstance(st0, dict) and "event_seq" in st0:
            last_seq = st0["event_seq"]
            quiet_since = time.monotonic()
            while time.monotonic() < native_cap:
                if check_live_fn:
                    check_live_fn()
                st = read_status()
                if not isinstance(st, dict) or "event_seq" not in st:
                    break
                now_p1 = time.monotonic()
                if st["event_seq"] != last_seq:
                    last_seq = st["event_seq"]
                    quiet_since = now_p1
                else:
                    native_quiet_ms = st.get("quiet_ms", 0)
                    if after_action_at is not None:
                        # Cap daemon's reported quiet_ms by wall time elapsed since the mutating
                        # action finished so stale pre-click quiet_ms cannot short-circuit settling
                        # before the action's AccessibilityEvent arrives.
                        elapsed_action_ms = max(0.0, (now_p1 - after_action_at) * 1000.0)
                        native_quiet_ms = min(native_quiet_ms, elapsed_action_ms)
                    if native_quiet_ms >= req_quiet or (now_p1 - quiet_since) * 1000 >= req_quiet:
                        snap = capture_fn()
                        if time.monotonic() >= deadline:
                            return {"settled": False, "mode": mode, "reason": "timeout",
                                    "waited_ms": round((time.monotonic() - started) * 1000, 1),
                                    "polls": 1, "ignored_volatile_nodes": [], "snapshot": snap}
                        return {
                            "settled": True,
                            "mode": mode,
                            "reason": "native_idle",
                            "waited_ms": round((time.monotonic() - started) * 1000, 1),
                            "polls": 1,
                            "event_seq": last_seq,
                            "ignored_volatile_nodes": [],
                            "snapshot": snap,
                        }
                time.sleep(min(0.025, max(0.0, native_cap - time.monotonic())))

    # Phase 2: Adaptive tree-stability loop with volatile-widget quarantine
    quarantined: set[str] = set()
    mutation_counts: dict[str, int] = {}
    polls = 0
    prev_map: dict[str, tuple] | None = None
    quiet_since: float | None = None
    last_snap: dict | None = None
    target_prev_bounds = None
    target_stable_hits = 0
    visual_prev = None

    while polls == 0 or time.monotonic() < deadline:
        if check_live_fn:
            check_live_fn()
        snap = capture_fn()
        polls += 1
        last_snap = snap
        now = time.monotonic()

        if now >= deadline:
            break

        # Target-scoped fast settling
        if target_mode:
            nodes = snap.get("nodes") or []
            if _selector_needs_index(target_selector):
                by_id, children_by_id = build_index(nodes)
            else:
                by_id, children_by_id = None, None
            matches = [n for n in nodes if match_node(n, target_selector, by_id, children_by_id)]
            actionable = [n for n in matches if not viewport or is_actionable(n, viewport)]
            if not actionable:
                target_prev_bounds = None
                target_stable_hits = 0
            else:
                b = actionable[0].get("bounds")
                if target_prev_bounds is not None and b == target_prev_bounds:
                    target_stable_hits += 1
                    if target_stable_hits >= 1:
                        return {
                            "settled": True,
                            "mode": mode,
                            "reason": "target_stable",
                            "waited_ms": round((now - started) * 1000, 1),
                            "polls": polls,
                            "ignored_volatile_nodes": sorted(quarantined),
                            "snapshot": snap,
                        }
                else:
                    target_prev_bounds = b
                    target_stable_hits = 0
            # In target mode with an explicit target_selector, never fall through to general screen
            # quiet while the requested target has not yet appeared and stabilized.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            poll_cap = max(0.025, min(0.25, req_quiet / 1000.0))
            time.sleep(min(poll_cap, remaining))
            continue

        # Sparse / canvas screen optional visual-stability fallback (<5 visible nodes)
        cur_map = _tree_map(snap, quarantined)
        if visual_sample_fn is not None and len(cur_map) < 5 and mode == "strict":
            try:
                cur_vis = visual_sample_fn()
                now = time.monotonic()
                if now >= deadline:
                    break
                if visual_prev is not None and cur_vis == visual_prev:
                    if quiet_since is None:
                        quiet_since = now
                    elif (now - quiet_since) * 1000 >= req_quiet and polls >= min_polls:
                        return {
                            "settled": True,
                            "mode": mode,
                            "reason": "visual_quiet",
                            "waited_ms": round((now - started) * 1000, 1),
                            "polls": polls,
                            "ignored_volatile_nodes": sorted(quarantined),
                            "snapshot": snap,
                        }
                else:
                    visual_prev = cur_vis
                    quiet_since = None
            except Exception:
                pass

        if prev_map is not None:
            if cur_map == prev_map:
                if quiet_since is None:
                    quiet_since = now
                elapsed_quiet = (now - quiet_since) * 1000.0
                if elapsed_quiet >= req_quiet and polls >= min_polls:
                    reason = "volatile_quarantined" if quarantined else "quiet"
                    post_changed = (
                        baseline_snapshot is not None
                        and _tree_map(baseline_snapshot, quarantined) != cur_map
                    )
                    return {
                        "settled": True,
                        "mode": mode,
                        "reason": reason,
                        "waited_ms": round((now - started) * 1000, 1),
                        "polls": polls,
                        "post_action_changed": post_changed,
                        "ignored_volatile_nodes": sorted(quarantined),
                        "snapshot": snap,
                    }
            else:
                # Identify which specific keys changed vs held steady (volatile-widget quarantine!)
                all_keys = set(prev_map.keys()) | set(cur_map.keys())
                changed_keys = {k for k in all_keys if prev_map.get(k) != cur_map.get(k)}
                steady_ratio = (len(all_keys) - len(changed_keys)) / float(max(1, len(all_keys)))
                newly_quarantined = False
                if steady_ratio >= 0.80 and changed_keys:
                    for k in changed_keys:
                        mutation_counts[k] = mutation_counts.get(k, 0) + 1
                        if mutation_counts[k] >= 3 and k not in quarantined:
                            quarantined.add(k)
                            newly_quarantined = True
                if newly_quarantined:
                    # Re-check immediately with quarantined volatile nodes excluded!
                    cur_map = _tree_map(snap, quarantined)
                    prev_filtered = {k: v for k, v in prev_map.items() if k not in quarantined}
                    if cur_map == prev_filtered:
                        if quiet_since is None:
                            quiet_since = now
                    else:
                        quiet_since = None
                else:
                    quiet_since = None
        else:
            quiet_since = now

        prev_map = cur_map
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        # Deadline-exact adaptive sleep
        poll_cap = max(0.025, min(0.25, req_quiet / 1000.0))
        if quiet_since is not None:
            rem_quiet = max(0.02, (req_quiet / 1000.0) - (time.monotonic() - quiet_since) + 0.003)
            sleep_s = min(poll_cap, rem_quiet, remaining)
        else:
            sleep_s = min(poll_cap, remaining)
        time.sleep(sleep_s)

    return {
        "settled": False,
        "mode": mode,
        "reason": "timeout",
        "waited_ms": round((time.monotonic() - started) * 1000, 1),
        "polls": polls,
        "ignored_volatile_nodes": sorted(quarantined),
        "snapshot": last_snap,
    }
