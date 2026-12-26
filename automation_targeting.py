"""Element targeting, matching, assertions, and interaction mixin for Automation."""

import sys

from contract import CommandError


def _auto():
    mod = sys.modules.get("automation")
    if mod is None:
        import automation as mod
    return mod


def _is_spin_box(node):
    roles = (str(node.get("role") or "") + " " + str(node.get("native_role") or "")).lower()
    return "spin" in roles and not _is_stepper(node)


def _is_stepper(node):
    """A pair of arrow buttons with no text field: macOS NSStepper (AXIncrementor), a stepper control."""
    roles = (str(node.get("role") or "") + " " + str(node.get("native_role") or "")).lower()
    return "incrementor" in roles or "stepper" in roles


def _is_editable_node(node):
    return bool((node.get("properties") or {}).get("editable")) or node.get("role") == "textbox"


class AutomationTargetingMixin:
    # Pause before re-observing a selector that matched nothing, so a screen transition can land (#93).
    SELECTOR_MISS_RECHECK_S = 0.2
    # States that describe one control's own value. Presence and visibility keep "any match" semantics.
    _STATE_CHECKS_PER_CONTROL = frozenset({"checked", "unchecked", "selected", "unselected"})
    STEPPER_MAX_CLICKS = 200
    _PASSWORD_PASTE_SETTLE_MAX_S = 0.45
    _PASSWORD_PASTE_FLOOR_S = 0.25
    _PASSWORD_PASTE_POLL_S = 0.04

    @staticmethod
    def matches(node, selector, nodes_by_id=None, children_by_id=None):
        return _auto().match_node(node, selector, nodes_by_id, children_by_id)

    def _select_matches(self, snapshot, selector):
        nodes = snapshot["nodes"]
        by_id, children_by_id = self._snapshot_index(snapshot)
        match_node = _auto().match_node
        matched = [node for node in nodes if match_node(node, selector, by_id, children_by_id)]
        return matched, by_id, children_by_id

    def _node_clip_rect(self, node, by_id=None):
        """Return the effective visible clip rect (left, top, right, bottom) for node within screen and enclosing containers."""
        width, height = self.session.size
        has_vp = width > 0 and height > 0
        left, top = (0, 0) if has_vp else (None, None)
        right, bottom = (width, height) if has_vp else (None, None)
        if not by_id or not isinstance(node, dict):
            return (left, top, right, bottom) if has_vp else None
        # Menus, popovers, sheets, dialogs, and windows can legitimately float outside parent windows.
        if node.get("role") in ("window", "sheet", "dialog", "popover", "menu", "menuitem"):
            return (left, top, right, bottom) if has_vp else None
        cur = node.get("parent_id")
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            anc = by_id.get(cur)
            if not anc:
                break
            arole = anc.get("role")
            ab = anc.get("bounds")
            if (
                arole in ("window", "scrollarea", "sheet", "dialog", "popover", "menu")
                and isinstance(ab, dict)
                and ab.get("width", 0) >= 20
                and ab.get("height", 0) >= 20
            ):
                al, at = ab["x"], ab["y"]
                ar, abot = ab["x"] + ab["width"], ab["y"] + ab["height"]
                if left is None:
                    left, top, right, bottom = al, at, ar, abot
                else:
                    left, top = max(left, al), max(top, at)
                    right, bottom = min(right, ar), min(bottom, abot)
                if arole in ("window", "sheet", "dialog", "popover", "menu"):
                    break
            cur = anc.get("parent_id")
        return (left, top, right, bottom) if left is not None else None

    def _is_node_actionable_in_tree(self, node, by_id=None):
        return _auto().is_actionable(node, self.session.size, clip_bounds=self._node_clip_rect(node, by_id))

    def _classify_target_state(self, node, snapshot=None, by_id=None):
        if by_id is None and isinstance(snapshot, dict):
            by_id, _ = self._snapshot_index(snapshot)
        clip = self._node_clip_rect(node, by_id)
        return _auto().classify_node_state(node, self.session.size, clip_bounds=clip)

    def _raise_for_node_state(self, node, state, current):
        clip = self._node_clip_rect(node, self._snapshot_index(current)[0]) if isinstance(current, dict) else None
        if state == "hidden":
            raise CommandError("element_not_visible", "The target element is hidden.", 422,
                               details={"element_id": node["id"], "reason": "hidden",
                                        "snapshot_id": current["snapshot_id"]})
        if state != "actionable":
            details = {
                "element_id": node["id"],
                "reason": state,
                "enabled": node.get("enabled"),
                "visible": node.get("visible"),
                "occluded": node.get("occluded", False),
                "snapshot_id": current["snapshot_id"],
            }
            if isinstance(node.get("bounds"), dict):
                details["bounds"] = node["bounds"]
            if isinstance(node.get("raw_bounds"), dict):
                details["raw_bounds"] = node["raw_bounds"]
            if clip is not None:
                details["clip_bounds"] = {"x": clip[0], "y": clip[1], "width": max(0, clip[2] - clip[0]),
                                          "height": max(0, clip[3] - clip[1])}
            if node.get("owner_app"):
                details["owner_app"] = node["owner_app"]
            if node.get("window_id"):
                details["window_id"] = node["window_id"]
            raise CommandError("element_not_actionable",
                               f"The element is not actionable ({state}).", 422,
                               details=details)

    def _resolve_target_node(self, params, *, require_actionable=True, _for_action=False):
        auto = _auto()
        if "ref" in params:
            try:
                prev_node, entry = self.history.resolve_ref(params["ref"])
            except ValueError as err:
                raise CommandError("invalid_arguments", str(err), 400,
                                   details={"ref": params["ref"]}) from None
            except KeyError as err:
                reason = err.args[0] if err.args else str(err)
                message = ("The ref came from an older snapshot; capture a fresh snapshot or diff."
                           if reason.startswith("ref_from_older_snapshot:")
                           else "The referenced snapshot generation has expired; refresh snapshot.")
                raise CommandError("stale_snapshot", message, 409,
                                   details={"ref": params["ref"], "reason": reason}) from None
            except LookupError:
                raise CommandError("element_not_found", f"Element reference '{params['ref']}' was not found.", 404,
                                   details={"ref": params["ref"]}) from None
            _, pinned_gen = auto.parse_ref(params["ref"])
            if pinned_gen is None and self.history.expired_ref_frame:
                raise CommandError("stale_snapshot", "Element refs expired after a UI mutation; capture a fresh snapshot or diff.", 409,
                                   details={"ref": params["ref"], "reason": "ref_frame_expired"})
            current = self.observe_live_tree()
            # Reconcile target in live tree by id first, then by exact role+label+accessibility_id+nearby bounds
            live = [n for n in current["nodes"] if n.get("id") == prev_node.get("id")]
            stable_fields = ("role", "label", "name", "text", "accessibility_id", "resource_id", "owner_app")
            pb = prev_node.get("bounds") or {}
            prev_lbl = auto.unified_label(
                prev_node.get("label"), prev_node.get("name"), prev_node.get("text")
            )
            prev_aid = prev_node.get("accessibility_id") or prev_node.get("resource_id") or ""
            has_identity = bool(prev_lbl or prev_aid)
            node = None
            if len(live) == 1 and all(live[0].get(k) == prev_node.get(k) for k in stable_fields):
                if has_identity or not pb:
                    node = live[0]
                elif (
                    live[0].get("bounds")
                    and abs(live[0]["bounds"]["x"] - pb.get("x", 0)) <= 12
                    and abs(live[0]["bounds"]["y"] - pb.get("y", 0)) <= 12
                ):
                    node = live[0]
            if node is None:
                prev_owner = prev_node.get("owner_app") or ""
                candidates = [
                    n for n in current["nodes"]
                    if n.get("role") == prev_node.get("role")
                    and auto.unified_label(n.get("label"), n.get("name"), n.get("text")) == prev_lbl
                    and (n.get("accessibility_id") or n.get("resource_id") or "") == prev_aid
                    and (not prev_owner or (n.get("owner_app") or "") == prev_owner)
                ]
                if len(candidates) == 1 and has_identity:
                    node = candidates[0]
                elif candidates and pb:
                    # Pick candidate whose bounds stayed within 12px (required when label & ID are empty).
                    near = [
                        c for c in candidates
                        if c.get("bounds")
                        and abs(c["bounds"]["x"] - pb.get("x", 0)) <= 12
                        and abs(c["bounds"]["y"] - pb.get("y", 0)) <= 12
                    ]
                    if len(near) == 1:
                        node = near[0]
            if node is None:
                details = {"ref": params["ref"], "snapshot_id": current["snapshot_id"], "reason": "target_missing"}
                obs_root = current["nodes"][0] if current.get("nodes") else {}
                if prev_node.get("owner_app") and obs_root.get("owner_app") and prev_node.get("owner_app") != obs_root.get("owner_app"):
                    details["reason"] = "foreground_changed"
                    details["expected_owner_app"] = prev_node.get("owner_app")
                    details["observed_owner_app"] = obs_root.get("owner_app")
                if prev_node.get("window_id") and obs_root.get("window_id") and prev_node.get("window_id") != obs_root.get("window_id"):
                    details["expected_window_id"] = prev_node.get("window_id")
                    details["observed_window_id"] = obs_root.get("window_id")
                raise CommandError("stale_snapshot", "The referenced element changed or disappeared after inspection.", 409,
                                   details=details)
        elif "id" in params and "snapshot_id" in params:
            snapshot = self.snapshot
            if not snapshot or params["snapshot_id"] != snapshot["snapshot_id"]:
                raise CommandError("stale_snapshot", "Refresh the element snapshot before targeting it.", 409,
                                   details={"snapshot_id": params["snapshot_id"], "element_id": params["id"],
                                            "reason": "snapshot_id_mismatch"})
            previous = [node for node in snapshot["nodes"] if node.get("id") == params["id"]]
            if len(previous) != 1:
                raise CommandError("element_not_found", "The element ID is not unique in this snapshot.", 404,
                                   details={"snapshot_id": params["snapshot_id"], "element_id": params["id"]})
            prev_node = previous[0]
            current = self.observe_live_tree()
            nodes = [node for node in current["nodes"] if node.get("id") == params["id"]]
            stable_fields = ("role", "label", "name", "text", "accessibility_id", "resource_id", "owner_app", "bounds")
            if (
                len(nodes) != 1
                or any(nodes[0].get(key) != prev_node.get(key) for key in stable_fields)
            ):
                details = {
                    "snapshot_id": params["snapshot_id"],
                    "live_snapshot_id": current["snapshot_id"],
                    "element_id": params["id"],
                    "reason": "target_changed" if len(nodes) == 1 else "target_missing",
                }
                obs_root = current["nodes"][0] if current.get("nodes") else {}
                if prev_node.get("owner_app") and obs_root.get("owner_app") and prev_node.get("owner_app") != obs_root.get("owner_app"):
                    details["reason"] = "foreground_changed"
                    details["expected_owner_app"] = prev_node.get("owner_app")
                    details["observed_owner_app"] = obs_root.get("owner_app")
                if prev_node.get("window_id") and obs_root.get("window_id") and prev_node.get("window_id") != obs_root.get("window_id"):
                    details["expected_window_id"] = prev_node.get("window_id")
                    details["observed_window_id"] = obs_root.get("window_id")
                raise CommandError("stale_snapshot", "The target changed after inspection.", 409, details=details)
            node = nodes[0]
        else:
            if "selector" not in params:
                raise CommandError(
                    "invalid_arguments",
                    "Provide selector, ref (@eN), or both id and snapshot_id.",
                    400,
                    details={"field": "params.selector", "reason": "missing_target"},
                )
            selector = params["selector"]
            current = self.observe_live_tree()
            matched, by_id, _ = self._select_matches(current, selector)
            if not matched:
                # A cached or mid-transition tree can miss an element that is already on screen (#93).
                # Confirm the miss against one forced fresh observation before reporting it.
                auto.time.sleep(self.SELECTOR_MISS_RECHECK_S)
                current = self.observe_live_tree(force_refresh=True)
                matched, by_id, _ = self._select_matches(current, selector)
            if not matched:
                raise CommandError("element_not_found", "No element matched the selector.", 404,
                                   details={"selector": selector, "snapshot_id": current["snapshot_id"],
                                            "reason": "not_found"})
            index = params.get("index", selector.get("index"))
            if index is not None:
                if index >= len(matched):
                    raise CommandError("element_not_found", "Selector index is out of range.", 404,
                                       details={"selector": selector, "matched": len(matched), "index": index})
                node = matched[index]
            elif len(matched) > 1:
                # Collapse matches that belong to a single ancestor-descendant chain (e.g. a button
                # and its inner text/image sharing the same label) while preserving ambiguity errors
                # for genuinely distinct sibling controls.
                matched_ids = {n["id"] for n in matched}
                roots = []
                for candidate in matched:
                    cur_parent = candidate.get("parent_id")
                    has_matched_ancestor = False
                    seen = set()
                    while cur_parent and cur_parent not in seen:
                        seen.add(cur_parent)
                        if cur_parent in matched_ids:
                            has_matched_ancestor = True
                            break
                        parent_node = by_id.get(cur_parent)
                        cur_parent = parent_node.get("parent_id") if parent_node else None
                    if not has_matched_ancestor:
                        roots.append(candidate)
                if len(roots) == 1:
                    interactive_roles = {"button", "switch", "checkbox", "radio", "tab", "menuitem",
                                         "textbox", "slider", "combobox", "link", "chip"}
                    preferred = [
                        n for n in matched
                        if (n.get("role") in interactive_roles or n.get("properties", {}).get("clickable"))
                        and self._is_node_actionable_in_tree(n, by_id)
                    ]
                    node = preferred[0] if preferred else roots[0]
                else:
                    actionable = [n for n in matched if self._is_node_actionable_in_tree(n, by_id)]
                    if len(actionable) == 1:
                        node = actionable[0]
                    elif (require_actionable or _for_action) and not actionable:
                        # All matching nodes are non-actionable (e.g. behind a modal, hidden, or disabled).
                        node = matched[0]
                    else:
                        raise CommandError(
                            "ambiguous_selector",
                            f"Selector matched {len(matched)} elements; narrow the selector or specify index.",
                            409,
                            details={"selector": selector, "matched": len(matched),
                                     "snapshot_id": current["snapshot_id"],
                                     "candidates": [{"id": n["id"], "role": n.get("role"), "label": n.get("label")}
                                                    for n in matched[:8]]},
                        )
            else:
                node = matched[0]

        if require_actionable:
            state = self._classify_target_state(node, current)
            self._raise_for_node_state(node, state, current)
        return node, current

    def _clipped_center(self, node, snapshot=None):
        bounds = node.get("bounds")
        if not isinstance(bounds, dict) or bounds.get("width", 0) <= 0 or bounds.get("height", 0) <= 0:
            raise CommandError("element_not_actionable", "The element has no visible bounds.", 422,
                               details={"element_id": node["id"], "reason": "offscreen"})
        snap = snapshot if isinstance(snapshot, dict) else self.snapshot
        by_id = self._snapshot_index(snap)[0] if isinstance(snap, dict) else None
        clip = self._node_clip_rect(node, by_id)
        left, top = bounds["x"], bounds["y"]
        right, bottom = bounds["x"] + bounds["width"], bounds["y"] + bounds["height"]
        if clip is not None:
            cl, ct, cr, cb = clip
            left, top = max(left, cl), max(top, ct)
            right, bottom = min(right, cr), min(bottom, cb)
        else:
            width, height = self.session.size
            if width > 0 and height > 0:
                left, top = max(0, left), max(0, top)
                right, bottom = min(width, right), min(height, bottom)
        if left >= right or top >= bottom:
            raise CommandError("element_not_actionable", "The element is outside the visible window or screen.", 422,
                               details={"element_id": node["id"], "reason": "offscreen"})
        return (left + right) // 2, (top + bottom) // 2, (left, top, right, bottom)

    @staticmethod
    def _match_chains(matches, by_id):
        """Group matches into ancestor-descendant chains (a button and its inner label are one chain)."""
        ids = {n["id"] for n in matches}
        chains = {}
        for node in matches:
            root = node["id"]
            cur = node.get("parent_id")
            seen = set()
            while cur and cur not in seen:
                seen.add(cur)
                if cur in ids:
                    root = cur
                parent = by_id.get(cur)
                cur = parent.get("parent_id") if parent else None
            chains.setdefault(root, []).append(node)
        return list(chains.values())

    def _state_satisfied(self, matches, state, expected, by_id, children_by_id):
        if state == "absent":
            return not matches, {}
        if not matches:
            return False, {"reason": "not_found"}
        if state in self._STATE_CHECKS_PER_CONTROL or expected:
            chains = self._match_chains(matches, by_id)
            if len(chains) > 1:
                # Distinct controls (two "Ligatures" checkboxes) must all satisfy the condition. Passing when
                # any one does let an assertion pass for both checked:true and checked:false (macOS report D6).
                results = [self._chain_satisfied(chain, state, expected, by_id, children_by_id) for chain in chains]
                if all(ok for ok, _ in results):
                    return True, {}
                failing = [chain[0]["id"] for chain, (ok, _) in zip(chains, results) if not ok]
                return False, {"reason": "not_all_matches", "matched_controls": len(chains),
                               "failing": failing[:8],
                               "hint": "Several controls match. Add index or narrow the selector.",
                               **next(m for ok, m in results if not ok)}
        return self._chain_satisfied(matches, state, expected, by_id, children_by_id)

    def _chain_satisfied(self, matches, state, expected, by_id, children_by_id):
        evaluate_node_expectation = _auto().evaluate_node_expectation
        last_mismatches = {}
        for node in matches:
            props = node.get("properties", {})
            ok = True
            if state == "visible":
                ok = node.get("visible") is True
            elif state == "hidden":
                ok = node.get("visible") is False
            elif state == "enabled":
                ok = node.get("enabled") is True
            elif state == "disabled":
                ok = node.get("enabled") is False
            elif state == "actionable":
                ok = self._is_node_actionable_in_tree(node, by_id)
            elif state == "focused":
                ok = props.get("focused") is True
            elif state == "checked":
                ok = props.get("checked") is True
            elif state == "unchecked":
                ok = props.get("checked") is False
            elif state == "selected":
                ok = props.get("selected") is True
            elif state == "unselected":
                ok = props.get("selected") is False
            if not ok:
                last_mismatches = {"state": {"expected": state, "observed": self._classify_target_state(node, by_id=by_id)}}
                continue
            if expected:
                exp_ok, mismatches = evaluate_node_expectation(
                    node, expected, by_id, children_by_id, self.session.size
                )
                if not exp_ok:
                    last_mismatches = mismatches
                    continue
            return True, {}
        return False, last_mismatches

    def find_element(self, name, params):
        auto = _auto()
        has_pair = "id" in params and "snapshot_id" in params
        has_short_ref = "ref" in params
        selector = params.get("selector")
        state = params.get("state", "present")
        expected = params.get("expected")

        resolved_id = None
        if has_short_ref:
            try:
                prev_node, _ = self.history.resolve_ref(params["ref"])
            except (KeyError, ValueError) as err:
                raise CommandError("stale_snapshot", "Refresh the snapshot before asserting on this ref.", 409,
                                   details={"ref": params["ref"], "reason": str(err)}) from None
            except LookupError:
                prev_node = None
            _, pinned_gen = auto.parse_ref(params["ref"])
            if pinned_gen is None and self.history.expired_ref_frame:
                raise CommandError("stale_snapshot", "Element refs expired after a UI mutation; capture a fresh snapshot or diff.", 409,
                                   details={"ref": params["ref"], "reason": "ref_frame_expired"})
            resolved_id = prev_node["id"] if prev_node else None
        elif has_pair:
            snapshot = self.snapshot
            if not snapshot or params["snapshot_id"] != snapshot["snapshot_id"]:
                raise CommandError("stale_snapshot", "Refresh the element snapshot before asserting on it.", 409,
                                   details={"snapshot_id": params["snapshot_id"], "element_id": params["id"]})
            resolved_id = params["id"]

        def observe(*, force_refresh=False, record_history=False):
            if has_short_ref or has_pair:
                fresh = self.capture_tree(force_refresh=force_refresh, _record_history=record_history)
                by_id, children_by_id = self._snapshot_index(fresh)
                node = by_id.get(resolved_id) if resolved_id is not None else None
                matches = [node] if node else []
                snapshot_out = fresh
            else:
                snapshot_out = self.capture_tree(
                    window_id=params.get("window_id"),
                    scope=params.get("scope"),
                    include_hidden=params.get("include_hidden", True),
                    force_refresh=force_refresh,
                    _record_history=record_history,
                )
                matches, by_id, children_by_id = self._select_matches(snapshot_out, selector)
                # `index` picks one node, as it does for element.click (macOS report D6).
                index = params.get("index", (selector or {}).get("index"))
                if index is not None:
                    matches = matches[index:index + 1]

            if state == "absent" and not matches and snapshot_out["truncated"]:
                raise CommandError("observation_incomplete", "The tree was truncated and cannot prove absence.", 422,
                                   details={"selector": selector, "snapshot_id": snapshot_out["snapshot_id"]})
            satisfied, mismatches = self._state_satisfied(matches, state, expected, by_id, children_by_id)
            return {
                "matched": len(matches),
                "snapshot_id": snapshot_out["snapshot_id"],
                "nodes": matches,
                "satisfied": satisfied,
                "mismatches": mismatches,
            }

        if name == "element.wait":
            timeout_ms = params.get("timeout_ms", 4000)
            interval = params.get("interval_ms", 200) / 1000.0
            deadline = auto.time.monotonic() + timeout_ms / 1000.0
            started = auto.time.monotonic()
            last_obs = None
            last_transient_error = None
            attempt = 0
            # #66: a single slow read can use up a short wait. When the deadline passes before any read succeeded,
            # one more read is made, so the condition is judged on the screen and not on the read's timeout.
            late_read_used = False
            while True:
                self.check_live()
                try:
                    obs = observe(force_refresh=(attempt > 0), record_history=False)
                    last_transient_error = None
                except CommandError as err:
                    attempt += 1
                    late_read = (err.retryable and last_obs is None and not late_read_used
                                 and auto.time.monotonic() >= deadline)
                    if late_read:
                        late_read_used = True
                        last_transient_error = err
                        auto.time.sleep(interval)
                        continue
                    if err.retryable and auto.time.monotonic() < deadline:
                        last_transient_error = err
                        remaining = deadline - auto.time.monotonic()
                        if remaining > 0:
                            retry_wait = (err.retry_after_ms / 1000.0) if err.retry_after_ms else interval
                            auto.time.sleep(min(remaining, max(interval, min(retry_wait, 1.0))))
                            continue
                    raise
                attempt += 1
                last_obs = obs
                self.check_live()
                if obs["satisfied"]:
                    if attempt > 1 or state == "absent":
                        self._mark_ui_transition()
                    obs.pop("mismatches", None)
                    return obs
                remaining = deadline - auto.time.monotonic()
                if remaining <= 0:
                    if last_obs is None and last_transient_error is not None:
                        raise last_transient_error
                    elapsed = round((auto.time.monotonic() - started) * 1000, 1)
                    if state != "absent" and last_obs["matched"] == 0:
                        raise CommandError(
                            "element_not_found",
                            "No matching element appeared before timeout.",
                            404,
                            details={"selector": selector, "state": state,
                                     "snapshot_id": last_obs["snapshot_id"], "elapsed_ms": elapsed},
                        )
                    raise CommandError(
                        "condition_timeout",
                        "The element condition was not satisfied before timeout.",
                        408,
                        details={"selector": selector, "state": state, "expected": expected,
                                 "snapshot_id": last_obs["snapshot_id"], "matched": last_obs["matched"],
                                 "mismatches": last_obs.get("mismatches"), "elapsed_ms": elapsed},
                    )
                auto.time.sleep(min(remaining, interval))

        observation = observe()
        if name == "element.assert" and not observation["satisfied"] and getattr(self, "_last_capture_batch_cached", False):
            # Re-verify once against a live tree before failing an assertion served from batch cache.
            observation = observe(force_refresh=True)
        mismatches = observation.pop("mismatches", {})
        if name == "element.assert" and not observation["satisfied"]:
            raise CommandError(
                "assertion_failed",
                "The element condition was not satisfied.",
                422,
                details={"selector": selector, "state": state, "expected": expected,
                         "snapshot_id": observation["snapshot_id"], "matched": observation["matched"],
                         "mismatches": mismatches},
            )
        return observation

    @staticmethod
    def _build_click_target_metadata(node, nodes):
        by_id = {n.get("id"): n for n in nodes if isinstance(n, dict) and n.get("id") is not None}
        in_modal = bool((node.get("properties") or {}).get("modal")) or (node.get("role") in ("alert", "sheet", "dialog", "popover"))
        cur = node.get("parent_id")
        seen = set()
        while cur and cur not in seen and not in_modal:
            seen.add(cur)
            parent = by_id.get(cur)
            if not parent:
                break
            if (parent.get("properties") or {}).get("modal") or parent.get("role") in ("alert", "sheet", "dialog", "popover"):
                in_modal = True
                break
            cur = parent.get("parent_id")
        meta = {
            "role": node.get("role") or "",
            "label": node.get("label") or node.get("name") or "",
            "identifier": node.get("accessibility_id") or node.get("resource_id") or "",
            "owner_app": node.get("owner_app") or "",
            "in_modal": in_modal,
        }
        if isinstance(node.get("bounds"), dict):
            meta["bounds"] = dict(node["bounds"])
        return meta

    def click_element(self, params, *, force_semantic=False):
        try_semantic_fn = getattr(self.driver, "try_semantic_click", None)
        is_simple_click = (
            params.get("button", "left") == "left"
            and params.get("count", 1) == 1
            and not params.get("hold_ms")
        )
        # Resolve target ONCE so snapshot_id validation never re-runs against the refreshed tree
        # and masks a 422 element_not_actionable as a 409 stale_snapshot.
        node, current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
        state = self._classify_target_state(node, current)
        if state != "actionable":
            # If the driver supports semantic Action clicks (e.g. Linux AT-SPI for Java ATK Wrapper /
            # Compose whose reported extents can shift offscreen), allow semantic activation on an
            # enabled, visible, non-occluded node using the already-resolved live node.
            if (
                state != "hidden"
                and callable(try_semantic_fn)
                and is_simple_click
                and node.get("enabled", True)
                and node.get("visible", True)
                and not node.get("occluded")
            ):
                self.check_live()
                sem = try_semantic_fn(node, current, force=force_semantic)
                if isinstance(sem, dict) and sem.get("ok"):
                    self.snapshot = None
                    self.history.expire_refs()
                    self._last_verified_desktop_tree = None
                    self._mark_ui_transition()
                    b = node.get("bounds") or {}
                    tx = int(b.get("x", 0) + b.get("width", 0) // 2) if b else 0
                    ty = int(b.get("y", 0) + b.get("height", 0) // 2) if b else 0
                    self.trace.click(node, current["nodes"], tx, ty)
                    return sem
            self._raise_for_node_state(node, state, current)

        if callable(try_semantic_fn) and is_simple_click:
            self.check_live()
            sem = try_semantic_fn(node, current, force=force_semantic)
            if isinstance(sem, dict) and sem.get("ok"):
                self.snapshot = None
                self.history.expire_refs()
                self._last_verified_desktop_tree = None
                self._mark_ui_transition()
                b = node.get("bounds") or {}
                tx = int(b.get("x", 0) + b.get("width", 0) // 2) if b else 0
                ty = int(b.get("y", 0) + b.get("height", 0) // 2) if b else 0
                self.trace.click(node, current["nodes"], tx, ty)
                return sem

        x, y, _ = self._clipped_center(node, current)
        self.check_live()
        click_params = {"x": x, "y": y}
        for key in ("button", "count", "hold_ms", "interval_ms"):
            if key in params:
                click_params[key] = params[key]
        if getattr(self.driver, "supports_semantic_click_target", False):
            click_params["_target"] = self._build_click_target_metadata(node, current.get("nodes") or ())
        result = self.dispatch("pointer.click", click_params)
        self.trace.click(node, current["nodes"], x, y)
        return result

    def toggle_element(self, params):
        auto = _auto()
        node, current = self._resolve_target_node(params, require_actionable=True)
        props = node.get("properties", {})
        before = props.get("checked")
        if before is None:
            before = props.get("selected")
        want = params.get("target_state")
        if want is not None and before is want:
            return {"toggled": False, "before": before, "after": before, "node": node,
                    "snapshot_id": current["snapshot_id"]}
        if want is not None and before is None:
            # A blind click cannot honour a target state: it turned a checked box off for target_state true
            # (Windows report D4).
            raise CommandError(
                "element_not_actionable",
                "The control does not expose its checked state, so target_state cannot be honoured. "
                "Use element.click and confirm the result with a screenshot.",
                422,
                details={"element_id": node.get("id"), "reason": "state_unreadable", "target_state": want},
            )
        x, y, _ = self._clipped_center(node)
        self.check_live()
        try_toggle_fn = getattr(self.driver, "try_semantic_toggle", None)
        sem = try_toggle_fn(node, current) if callable(try_toggle_fn) else None
        toggled_ok = isinstance(sem, dict) and bool(sem.get("ok"))
        native_source = sem.get("source") if toggled_ok else None
        if not toggled_ok:
            try_semantic_fn = getattr(self.driver, "try_semantic_click", None)
            sem = try_semantic_fn(node, current) if callable(try_semantic_fn) else None
        if isinstance(sem, dict) and sem.get("ok"):
            self.snapshot = None
            self.history.expire_refs()
            self._last_verified_desktop_tree = None
            self._mark_ui_transition()
        else:
            self.dispatch("pointer.click", {"x": x, "y": y})
        self.trace.click(node, current["nodes"], x, y)
        if native_source:
            auto.time.sleep(0.03)
            owner_app = node.get("owner_app")
            has_ident = bool(node.get("accessibility_id"))
            identity = {key: node.get(key) for key in ("accessibility_id", "owner_app", "role")}
            expected = want if want is not None else (not before if before is not None else None)
            deadline = auto.time.monotonic() + 5
            after_node = None
            poll_s = 0.05
            while True:
                self.check_live()
                after_tree = self.observe_live_tree(scope="active", force_refresh=True)
                if has_ident:
                    matches = [candidate for candidate in after_tree["nodes"]
                               if all(candidate.get(key) == value for key, value in identity.items())
                               and candidate.get("visible") and candidate.get("enabled", True)]
                else:
                    matches = [candidate for candidate in after_tree["nodes"]
                               if candidate.get("id") == node.get("id")
                               and candidate.get("visible") and candidate.get("enabled", True)]
                fg_ok = (not owner_app) or (after_tree.get("foreground_app") == owner_app)
                if fg_ok and len(matches) == 1:
                    after_node = matches[0]
                    ap = after_node.get("properties") or {}
                    cur_val = ap.get("checked") if ap.get("checked") is not None else ap.get("selected")
                    if expected is None or cur_val is expected:
                        break
                else:
                    after_node = None
                if auto.time.monotonic() >= deadline:
                    break
                auto.time.sleep(poll_s)
                poll_s = min(0.15, poll_s * 1.5)
        else:
            auto.time.sleep(0.03)
            after_tree = self.observe_live_tree()
            after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
            if after_node is not None:
                ap = after_node.get("properties", {})
                cur_after = ap.get("checked") if ap.get("checked") is not None else ap.get("selected")
                expected_after = want if want is not None else (not before if before is not None else None)
                if expected_after is not None and cur_after is not expected_after:
                    auto.time.sleep(0.12)
                    after_tree = self.observe_live_tree(force_refresh=True)
                    after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        if not native_source and after_node is None and "selector" in params:
            # Re-find by non-state part of selector
            base_sel = {k: v for k, v in params["selector"].items() if k != "properties"}
            if base_sel:
                matched, _, _ = self._select_matches(after_tree, base_sel)
                if len(matched) == 1:
                    after_node = matched[0]
        after = None
        if after_node:
            ap = after_node.get("properties", {})
            after = ap.get("checked") if ap.get("checked") is not None else ap.get("selected")
        if want is not None and after is not None and after is not want:
            raise CommandError(
                "state_mismatch", "The control did not reach the requested state.", 409,
                details={"element_id": node.get("id"), "target_state": want, "before": before, "after": after},
                retryable=False,
            )
        return {
            "toggled": True,
            "before": before,
            "after": after,
            # A readable control that did not move reports changed: false, not null (iOS report D2).
            "changed": (before != after) if before is not None and after is not None else None,
            "node": after_node,
            "snapshot_id": after_tree["snapshot_id"],
            **({"source": native_source} if native_source else {}),
        }

    def adjust_element(self, params, *, resolved=None):
        auto = _auto()
        if resolved is not None:
            node, current = resolved
            state = self._classify_target_state(node, current)
            self._raise_for_node_state(node, state, current)
        else:
            node, current = self._resolve_target_node(params, require_actionable=True)
        before_val = node.get("numeric_value")
        if before_val is None:
            before_val = auto.parse_numeric_value(node.get("value") or node.get("text"))
        desktop = getattr(self.session, "target", None) in ("linux", "windows", "macos")
        if desktop and auto._is_stepper(node):
            if "percent" in params:
                raise CommandError("invalid_arguments", "A stepper has no range to set as a percent. Use value or direction.",
                                   400, details={"field": "params.percent", "reason": "stepper",
                                                 "element_id": node.get("id")})
            return self._adjust_stepper(node, current, params, before_val)
        if "percent" not in params and auto._is_spin_box(node) and desktop:
            return self._adjust_spin_box(node, current, params, before_val)

        if "percent" in params:
            target_pct = float(params["percent"])
        elif "value" in params:
            v = float(params["value"])
            target_pct = v * 100.0 if 0.0 <= v <= 1.0 else max(0.0, min(100.0, v))
        else:
            step = 10.0 * params.get("steps", 1)
            cur_pct = (before_val * 100.0 if before_val is not None and 0.0 <= before_val <= 1.0
                       else (before_val if before_val is not None else 50.0))
            target_pct = max(0.0, min(100.0, cur_pct + (step if params["direction"] == "increment" else -step)))

        method = "drag"
        if hasattr(self.driver, "adjust_slider"):
            native = self.driver.adjust_slider(node, target_pct)
            if native:
                method = native.get("method", "native")
                self._mark_ui_transition()

        if method == "drag":
            _, _, (left, top, right, bottom) = self._clipped_center(node)
            width = right - left
            cy = (top + bottom) // 2
            inset = max(4, min(16, width // 14))
            usable = max(1, width - 2 * inset)
            cur_ratio = (before_val if before_val is not None and 0.0 <= before_val <= 1.0 else 0.5)
            start_x = int(round(left + inset + usable * cur_ratio))
            end_x = int(round(left + inset + usable * (target_pct / 100.0)))
            # At the ends, release past the track so the slider clamps to its limit. Releasing on the
            # inset point stopped one pixel short of the maximum (0.9947 for percent 100, macOS report D5).
            if target_pct >= 100.0:
                end_x = right - 1
            elif target_pct <= 0.0:
                end_x = left
            if abs(end_x - start_x) < 2:
                start_x = left + width // 2
            self.check_live()
            self.dispatch("pointer.drag", self._drag_params({
                "x": start_x, "y": cy, "end_x": end_x, "end_y": cy,
                "duration_ms": 600, "steps": 60, "hold_ms": 60,
            }))

        auto.time.sleep(0.03)
        after_tree = self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        after_val = None
        if after_node:
            after_val = after_node.get("numeric_value")
            if after_val is None:
                after_val = auto.parse_numeric_value(after_node.get("value") or after_node.get("text"))
        if before_val is not None and after_val == before_val:
            auto.time.sleep(0.12)
            after_tree = self.observe_live_tree(force_refresh=True)
            after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
            after_val = None
            if after_node:
                after_val = after_node.get("numeric_value")
                if after_val is None:
                    after_val = auto.parse_numeric_value(after_node.get("value") or after_node.get("text"))
        result = {
            "method": method,
            "target_percent": round(target_pct, 2),
            "before_value": before_val,
            "after_value": after_val,
            "node": after_node,
            "snapshot_id": after_tree["snapshot_id"],
        }
        if before_val is not None and after_val is not None:
            result["changed"] = after_val != before_val
        return result

    def _stepper_value(self, node_id):
        auto = _auto()
        tree = self.observe_live_tree(force_refresh=True)
        node = next((n for n in tree["nodes"] if n.get("id") == node_id), None)
        value = None
        if node:
            value = node.get("numeric_value")
            if value is None:
                value = auto.parse_numeric_value(node.get("value") or node.get("text"))
        return node, value, tree

    def _adjust_stepper(self, node, current, params, before_val):
        """Click the upper or lower arrow of a stepper. A stepper is not a range control: dragging it moved
        the macOS font size from 13 to 9 for `direction: increment` (macOS report D4)."""
        auto = _auto()
        _, _, (left, top, right, bottom) = self._clipped_center(node, current)
        cx = (left + right) // 2
        upper = (cx, top + max(1, (bottom - top) // 4))
        lower = (cx, bottom - max(1, (bottom - top) // 4) - 1)

        def click(point, count):
            for _ in range(count):
                self.check_live()
                self.dispatch("pointer.click", {"x": point[0], "y": point[1]})
                auto.time.sleep(0.05)

        node_id = node["id"]
        if "value" in params:
            wanted = float(params["value"])
            if before_val is None:
                raise CommandError("element_not_actionable", "The stepper exposes no number to step from.", 422,
                                   details={"element_id": node_id, "reason": "value_unreadable"})
            if wanted == before_val:
                return {"method": "click_arrows", "clicks": 0, "before_value": before_val, "after_value": before_val,
                        "node": node, "snapshot_id": current["snapshot_id"], "value_verification": "verified"}
            point = upper if wanted > before_val else lower
            click(point, 1)
            after_node, after_val, tree = self._stepper_value(node_id)
            clicks = 1
            step = abs(after_val - before_val) if after_val is not None else 0
            if step > 0 and after_val != wanted:
                remaining = int(round(abs(wanted - after_val) / step))
                remaining = min(remaining, self.STEPPER_MAX_CLICKS - clicks)
                click(upper if wanted > after_val else lower, remaining)
                clicks += remaining
                after_node, after_val, tree = self._stepper_value(node_id)
            expected = wanted
        else:
            steps = int(params.get("steps", 1))
            click(upper if params["direction"] == "increment" else lower, steps)
            clicks = steps
            after_node, after_val, tree = self._stepper_value(node_id)
            expected = None
        result = {"method": "click_arrows", "clicks": clicks, "before_value": before_val, "after_value": after_val,
                  "node": after_node, "snapshot_id": tree["snapshot_id"]}
        if after_val is None or before_val is None:
            result["value_verification"] = "unverified"
            return result
        moved_wrong_way = expected is None and (
            (params["direction"] == "increment" and after_val < before_val)
            or (params["direction"] == "decrement" and after_val > before_val))
        if (expected is not None and after_val != expected) or after_val == before_val or moved_wrong_way:
            raise CommandError(
                "value_mismatch", "The stepper does not show the requested value.", 409,
                details={"requested": expected, "direction": params.get("direction"), "before_value": before_val,
                         "after_value": after_val, "element_id": node_id, "method": "click_arrows",
                         "clicks": clicks},
                retryable=False,
            )
        result["value_verification"] = "verified"
        return result

    def _adjust_spin_box(self, node, current, params, before_val):
        """Set or step a desktop spin box. `value` is the number to show, not a percent, and the
        box is typed into or stepped with the arrow keys: a pointer drag does nothing to a spin box."""
        auto = _auto()
        if "value" in params:
            number = float(params["value"])
            text = str(int(number)) if number.is_integer() else repr(number)
            node, _current, _sem = self._activate_for_focus({"id": node["id"]}, resolved=(node, current))
            auto.time.sleep(0.1)
            self.dispatch("text.insert", {"text": text, "replace": True, "verify_text": False})
            method, expected = "type", number
        else:
            node, _current, _sem = self._activate_for_focus({"id": node["id"]}, resolved=(node, current))
            key = "up" if params["direction"] == "increment" else "down"
            for _ in range(int(params.get("steps", 1))):
                self.dispatch("keyboard.press", {"keys": [key]})
            method, expected = "keys", None
        auto.time.sleep(0.15)
        after_tree = self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        after_val = None
        if after_node:
            after_val = after_node.get("numeric_value")
            if after_val is None:
                after_val = auto.parse_numeric_value(after_node.get("value") or after_node.get("text") or after_node.get("name"))
        result = {"method": method, "before_value": before_val, "after_value": after_val,
                  "node": after_node, "snapshot_id": after_tree["snapshot_id"]}
        if after_val is None:
            result["value_verification"] = "unverified"
            return result
        wanted_change = expected is None or before_val is None or expected != before_val
        if (expected is not None and after_val != expected) or (wanted_change and before_val is not None and after_val == before_val):
            raise CommandError(
                "value_mismatch", "The spin box does not show the requested value.", 409,
                details={"requested": expected, "direction": params.get("direction"), "before_value": before_val,
                         "after_value": after_val, "element_id": node.get("id"), "method": method},
                retryable=False,
            )
        result["value_verification"] = "verified"
        return result

    def _activate_for_focus(self, params, *, force_semantic=False, resolved=None):
        """Resolve a target element once and focus/activate it, preferring toolkit-native
        semantic focus/click when coordinates are unreliable (e.g. Linux Java ATK Wrapper #68)."""
        try_focus_fn = getattr(self.driver, "try_semantic_focus", None)
        try_click_fn = getattr(self.driver, "try_semantic_click", None)
        if resolved is not None:
            node, current = resolved
        else:
            node, current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
        state = self._classify_target_state(node, current)

        def _try_semantic():
            for fn in (try_focus_fn, try_click_fn):
                if callable(fn):
                    res = fn(node, current, force=force_semantic)
                    if isinstance(res, dict) and res.get("ok"):
                        self.snapshot = None
                        self.history.expire_refs()
                        self._last_verified_desktop_tree = None
                        self._mark_ui_transition()
                        return res
            return None

        if state != "actionable":
            if (
                state != "hidden"
                and (callable(try_focus_fn) or callable(try_click_fn))
                and node.get("enabled", True)
                and node.get("visible", True)
                and not node.get("occluded")
            ):
                self.check_live()
                sem = _try_semantic()
                if sem is not None:
                    return node, current, sem
            self._raise_for_node_state(node, state, current)

        if callable(try_focus_fn) or callable(try_click_fn):
            self.check_live()
            sem = _try_semantic()
            if sem is not None:
                return node, current, sem

        x, y, _ = self._clipped_center(node, current)
        self.check_live()
        self.dispatch("pointer.click", {"x": x, "y": y})
        return node, current, None

    @staticmethod
    def _observable_node_text_signature(node):
        if not isinstance(node, dict):
            return (0, 0)
        text_val = node.get("text")
        val_val = node.get("value")
        t_len = len(str(text_val)) if text_val not in (None, "") else 0
        v_len = len(str(val_val)) if val_val not in (None, "") else 0
        return (t_len, v_len)

    def _clear_password_clipboard_after_paste(self, node, pasted_text, *, paste_consumed=False):
        """Wait only as long as needed for an async desktop Ctrl+V/Cmd+V paste into a
        password field to be consumed before wiping the session clipboard (#69).
        Fail-closed: always clears the clipboard in finally."""
        auto = _auto()
        if "clipboard.set" not in self.capabilities():
            return
        if getattr(self.driver, "secure_text_bypasses_clipboard", False) is True:
            return  # The driver typed the secret without the pasteboard (x86Sim, #130): nothing to wipe.
        try:
            if pasted_text and not paste_consumed:
                before_sig = self._observable_node_text_signature(node)
                node_id = node.get("id")
                started = auto.time.monotonic()
                has_tree = "tree.snapshot" in self.capabilities()
                while True:
                    elapsed = auto.time.monotonic() - started
                    if elapsed >= self._PASSWORD_PASTE_SETTLE_MAX_S:
                        break
                    auto.time.sleep(min(self._PASSWORD_PASTE_POLL_S, self._PASSWORD_PASTE_SETTLE_MAX_S - elapsed))
                    elapsed = auto.time.monotonic() - started
                    if has_tree and node_id is not None:
                        try:
                            after_tree = self.observe_live_tree()
                            after_node = next((n for n in after_tree["nodes"] if n.get("id") == node_id), None)
                            if after_node is not None:
                                after_sig = self._observable_node_text_signature(after_node)
                                # Exit immediately if the toolkit exposes bullet/value length change.
                                if after_sig != before_sig and (after_sig[0] > 0 or after_sig[1] > 0):
                                    break
                        except (OSError, RuntimeError, CommandError):
                            has_tree = False
                    # When the accessibility tree strictly redacts password text to "", wait up to
                    # the bounded delivery floor so async EDT/AppKit/Win32 paste handlers read it.
                    if elapsed >= self._PASSWORD_PASTE_FLOOR_S:
                        break
        finally:
            try:
                self.driver.execute("clipboard.set", {"text": ""})
            except (OSError, RuntimeError):
                pass

    def focus_element(self, params):
        node, _current, sem = self._activate_for_focus(params)
        _auto().time.sleep(0.1)
        after_tree = self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        focused = after_node.get("properties", {}).get("focused") if after_node else None
        result = {"focused": focused, "node": after_node, "snapshot_id": after_tree["snapshot_id"]}
        if sem is not None:
            result["method"] = sem.get("method")
        return result

    def set_element_value(self, params):
        auto = _auto()
        node, current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
        if node.get("role") == "slider" or node.get("properties", {}).get("adjustable"):
            num = auto.parse_numeric_value(params["value"])
            if num is None:
                raise CommandError("invalid_arguments", "Slider value must be numeric or percentage.")
            adj_params = {k: params[k] for k in ("ref", "id", "snapshot_id", "selector", "index") if k in params}
            if "snapshot_id" in adj_params:
                adj_params["snapshot_id"] = current["snapshot_id"]
            adj_params["value"] = num
            return self.adjust_element(adj_params, resolved=(node, current))
        replace = params.get("replace", True)
        text = str(params["value"])
        is_password = bool(node.get("properties", {}).get("password"))
        verified_replace = getattr(self.driver, "replace_text", None)
        res = None
        self._last_verified_desktop_tree = None
        reused_desktop_tree = None
        if replace and callable(verified_replace):
            state = self._classify_target_state(node, current)
            self._raise_for_node_state(node, state, current)
            self.check_live()
            self.snapshot = None
            self.history.expire_refs()
            try:
                res = verified_replace({"text": text}, target=node)
            finally:
                self._mark_ui_transition()
        else:
            node, _current, _sem = self._activate_for_focus(params, resolved=(node, current))
            auto.time.sleep(0.1)
            insert_params = {"text": text, "replace": replace}
            if node.get("resource_id") and getattr(self.driver, "accepts_text_target", False):
                insert_params["_target_resource_id"] = node["resource_id"]
            if getattr(self.driver, "accepts_text_target_bounds", False) and isinstance(node.get("bounds"), dict):
                insert_params["_target_bounds"] = dict(node["bounds"])
            if is_password:
                insert_params["_sensitive"] = True
            elif (
                self._desktop_text_mode("text.insert", insert_params)
                and auto._is_editable_node(node)
                and (node.get("properties") or {}).get("focused") is True
            ):
                bv = self._field_value(node)
                if bv is not None and len(bv) < self.TEXT_READBACK_LIMIT:
                    insert_params["_before_field"] = (node["id"], bv)
                    insert_params["_node_id"] = node["id"]
            paste_consumed = False
            try:
                res = self.dispatch("text.insert", insert_params)
                if isinstance(res, dict):
                    paste_consumed = bool(res.pop("_paste_consumed", False))
            finally:
                if is_password:
                    self._clear_password_clipboard_after_paste(node, text, paste_consumed=paste_consumed)
            reused_desktop_tree = self._last_verified_desktop_tree
            self._last_verified_desktop_tree = None
        after_tree = reused_desktop_tree if isinstance(reused_desktop_tree, dict) else self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        if after_node is None and "selector" in params:
            # Positional ids can shift after the edit (macOS report D14): find the control again.
            base_sel = {k: v for k, v in params["selector"].items() if k not in ("properties", "text", "value")}
            matched = self._select_matches(after_tree, base_sel)[0] if base_sel else []
            index = params.get("index", base_sel.get("index"))
            if index is not None and index < len(matched):
                after_node = matched[index]
            elif len(matched) == 1:
                after_node = matched[0]
        result = {"applied": True, "node": after_node, "snapshot_id": after_tree["snapshot_id"]}
        if is_password or after_node is None:
            result["value_verification"] = "unverified"
            return result
        if not text and isinstance(res, dict) and res.get("verified") is True:
            result["value_verification"] = "verified"
            return result
        shown = after_node.get("value") if after_node.get("value") is not None else after_node.get("text")
        before_shown = node.get("value") if node.get("value") is not None else node.get("text")
        if not isinstance(shown, str) or (not shown and not text):
            result["value_verification"] = "unverified"
        elif shown.replace("\r\n", "\n") == (text if replace else (before_shown or "") + text) or (
                replace and shown.strip() == text.strip()):
            result["value_verification"] = "verified"
        elif shown == before_shown:
            # Nothing changed: the control did not take the value (a Win32 combo kept "10", Windows report D6).
            result["applied"] = False
            result["value_verification"] = "unchanged"
            result["value"] = shown[:self.TEXT_READBACK_LIMIT]
        else:
            result["value_verification"] = "different"
            result["value"] = shown[:self.TEXT_READBACK_LIMIT]
        return result

    def _scoped_text(self, name, params):
        auto = _auto()
        verified_replace = getattr(self.driver, "replace_text", None)
        if name == "text.replace" and callable(verified_replace):
            if ("id" in params) != ("snapshot_id" in params):
                raise CommandError("invalid_arguments", "Provide both id and snapshot_id for the replacement target.")
            try:
                node, _current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
            except CommandError as err:
                raise CommandError(err.code, "The replacement target could not be resolved.", err.status) from None
            self.check_live()
            self.snapshot = None
            self.history.expire_refs()
            try:
                return verified_replace(params, target=node)
            finally:
                self._mark_ui_transition()
        node, _current, _sem = self._activate_for_focus(params)
        auto.time.sleep(0.18)
        if params.get("verify_focus"):
            tree = self.observe_live_tree()
            refreshed = next((n for n in tree["nodes"] if n.get("id") == node["id"]), None)
            if refreshed is None:
                raise CommandError("element_not_actionable", "Target element disappeared before focus could be verified.", 422,
                                   details={"element_id": node["id"], "reason": "target_missing"})
            if refreshed.get("properties", {}).get("focused") is False:
                raise CommandError("element_not_actionable", "Target element did not accept focus.", 422,
                                   details={"element_id": node["id"], "reason": "not_focused"})
        clean = {k: v for k, v in params.items() if k not in ("selector", "id", "snapshot_id", "ref", "index", "verify_focus")}
        if node.get("resource_id") and getattr(self.driver, "accepts_text_target", False):
            clean["_target_resource_id"] = node["resource_id"]
        if getattr(self.driver, "accepts_text_target_bounds", False) and isinstance(node.get("bounds"), dict):
            clean["_target_bounds"] = dict(node["bounds"])
        is_password = bool(node.get("properties", {}).get("password"))
        pasted_text = str(clean.get("text", "")) if name in ("text.insert", "text.replace") else ""
        if is_password and (pasted_text or name == "text.clear"):
            # A clear aimed at a password field is secure entry too: x86Sim clears it natively (#130).
            clean["_sensitive"] = True
        text_mode = None if is_password else self._desktop_text_mode(name, params)
        before_field = None
        if text_mode and auto._is_editable_node(node):
            before_value = self._field_value(node)
            before_field = (node["id"], before_value) if before_value is not None else None
        self.snapshot = None
        self.history.expire_refs()
        paste_consumed = False
        try:
            res = self.driver.execute(name, clean)
            if isinstance(res, dict):
                paste_consumed = bool(res.pop("_paste_consumed", False))
        finally:
            self._mark_ui_transition()
            if is_password:
                self._clear_password_clipboard_after_paste(node, pasted_text, paste_consumed=paste_consumed)
        if is_password and self._desktop_text_mode(name, params):
            res = {**(res or {}), "text_verification": "unverified"}
        elif text_mode:
            res = self._verify_desktop_text(text_mode, params, res, before_field, node_id=node.get("id"))
        return res

    def perform_element_action(self, params):
        action = params["action"]
        args = params.get("args", {})
        target = {k: params[k] for k in ("id", "snapshot_id", "ref", "selector", "index") if k in params}
        if action == "click":
            force_sem = str(args.get("method") or "").lower() in ("action", "atspi", "semantic", "jab")
            return self.click_element(target, force_semantic=force_sem)
        if action == "long_click":
            return self.click_element({**target, "hold_ms": args.get("duration_ms", 800)})
        if action == "toggle":
            return self.toggle_element({**target, **({"target_state": args["target_state"]} if "target_state" in args else {})})
        if action == "focus":
            return self.focus_element(target)
        if action in ("increment", "decrement"):
            return self.adjust_element({**target, "direction": action, "steps": args.get("steps", 1)})
        if action == "set_value":
            return self.set_element_value({**target, "value": str(args.get("value", ""))})
        if action == "clear":
            return self._scoped_text("text.clear", target)
        if action in ("scroll_forward", "scroll_backward"):
            direction = "down" if action == "scroll_forward" else "up"
            return self.scroll_element({**target, "direction": direction})
        if action == "dismiss":
            return self.handle_alert("alert.dismiss", {})
        raise CommandError("unsupported_capability", f"Semantic action '{action}' is not supported.", 422,
                           details={"action": action})
