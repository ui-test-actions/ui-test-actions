"""Scrolling, viewport geometry, and element drag mixin for Automation."""

import hashlib
import json
import sys

from contract import CommandError


def _auto():
    mod = sys.modules.get("automation")
    if mod is None:
        import automation as mod
    return mod


class AutomationScrollMixin:
    def _is_comfortably_in_view(self, node, by_id=None):
        """Return True when node is actionable and comfortably visible inside its enclosing window/scrollarea."""
        clip = self._node_clip_rect(node, by_id)
        if not _auto().is_actionable(node, self.session.size, clip_bounds=clip):
            return False
        if clip is None:
            return True
        b = node.get("bounds")
        if not isinstance(b, dict):
            return False
        cl, ct, cr, cb = clip
        ix1, iy1 = max(b["x"], cl), max(b["y"], ct)
        ix2, iy2 = min(b["x"] + b["width"], cr), min(b["y"] + b["height"], cb)
        if ix2 <= ix1 or iy2 <= iy1:
            return False
        vis_w, vis_h = ix2 - ix1, iy2 - iy1
        raw = node.get("raw_bounds") or b
        rw, rh = max(1, raw.get("width", b["width"])), max(1, raw.get("height", b["height"]))
        clip_w, clip_h = max(1, cr - cl), max(1, cb - ct)
        # Require the visible slice inside the enclosing window/scrollarea to cover a comfortable
        # clickable portion (not barely peeking above the window edge / macOS Dock).
        min_h = min(rh, clip_h, max(12, int(rh * 0.6)))
        min_w = min(rw, clip_w, max(12, int(rw * 0.6)))
        if vis_h < min_h or vis_w < min_w:
            return False
        # If the element fits completely inside the clip rect with room to spare, prefer scrolling
        # it fully inside rather than leaving it straddling the top/bottom clip edge.
        if rh <= clip_h - 16 and (raw["y"] < ct or raw["y"] + rh > cb):
            return False
        return True

    def _uses_wheel_scroll(self):
        return (
            getattr(self.session, "target", None) in ("macos", "windows", "linux")
            and "pointer.scroll" in self.capabilities()
        )

    def _drag_params(self, params):
        """Leaves out the `steps` hint for a driver that interpolates gestures itself (x86sim refuses it)."""
        if getattr(self.driver, "controls_gesture_interpolation", False) is True:
            return {key: value for key, value in params.items() if key != "steps"}
        return params

    def _scroll_inside_bounds(self, bounds, direction, distance=0.65, duration_ms=400, *, target_point=None):
        width, height = self.session.size
        left = max(0, bounds["x"])
        top = max(0, bounds["y"])
        right = min(width - 1, bounds["x"] + bounds["width"] - 1)
        bottom = min(height - 1, bounds["y"] + bounds["height"] - 1)
        bw, bh = max(1, right - left), max(1, bottom - top)
        cx, cy = (left + right) // 2, (top + bottom) // 2
        pad_x = min(max(8, int(bw * 0.15)), bw // 3)
        pad_y = min(max(8, int(bh * 0.15)), bh // 3)
        if target_point is not None:
            tx, ty = target_point
            if direction in ("down", "up") and left <= tx <= right:
                cx = max(left + pad_x, min(right - pad_x, int(tx)))
            elif direction in ("left", "right") and top <= ty <= bottom:
                cy = max(top + pad_y, min(bottom - pad_y, int(ty)))
        span_x = max(10, int((bw - 2 * pad_x) * distance))
        span_y = max(10, int((bh - 2 * pad_y) * distance))
        if direction == "down":
            start_x, start_y = cx, min(bottom - pad_y, cy + span_y // 2)
            end_x, end_y = cx, max(top + pad_y, cy - span_y // 2)
        elif direction == "up":
            start_x, start_y = cx, max(top + pad_y, cy - span_y // 2)
            end_x, end_y = cx, min(bottom - pad_y, cy + span_y // 2)
        elif direction == "right":
            start_x, start_y = min(right - pad_x, cx + span_x // 2), cy
            end_x, end_y = max(left + pad_x, cx - span_x // 2), cy
        else:  # left
            start_x, start_y = max(left + pad_x, cx - span_x // 2), cy
            end_x, end_y = min(right - pad_x, cx + span_x // 2), cy
        self.check_live()
        if self._uses_wheel_scroll():
            ticks = max(3, min(30, round(distance * 15)))
            scroll_params = {"x": cx, "y": cy}
            if direction == "down":
                scroll_params["dy"] = ticks
            elif direction == "up":
                scroll_params["dy"] = -ticks
            elif direction == "right":
                scroll_params["dx"] = ticks
            else:
                scroll_params["dx"] = -ticks
            self.dispatch("pointer.scroll", scroll_params)
            return {
                "method": "wheel",
                "point": [cx, cy],
                "dx": scroll_params.get("dx", 0),
                "dy": scroll_params.get("dy", 0),
                "start": [start_x, start_y],
                "end": [end_x, end_y],
            }
        if getattr(self.driver, "controls_gesture_interpolation", False) is True:
            # A held drag would pick an item up instead of scrolling the list.
            self.dispatch("pointer.swipe", {
                "x": start_x, "y": start_y, "end_x": end_x, "end_y": end_y, "duration_ms": duration_ms,
            })
            return {"method": "swipe", "start": [start_x, start_y], "end": [end_x, end_y]}
        drag_params = {
            "x": start_x, "y": start_y, "end_x": end_x, "end_y": end_y,
            "duration_ms": duration_ms, "steps": 30,
        }
        if getattr(self.session, "target", None) == "android":
            # Hold briefly at the end point so Android/Compose VelocityTracker zeroes fling
            # momentum and avoids launching stretch overscroll spring animations (#190).
            drag_params["end_hold_ms"] = 80
        self.dispatch("pointer.drag", drag_params)
        return {"method": "drag", "start": [start_x, start_y], "end": [end_x, end_y]}

    def scroll_element(self, params):
        if "id" in params or "selector" in params or "ref" in params:
            node, current = self._resolve_target_node(params, require_actionable=False)
            bounds = self._effective_scroll_bounds(current, node, node)
            if not node.get("bounds"):
                raise CommandError("element_not_actionable", "Scroll container has no visible bounds.", 422)
        else:
            w, h = self.session.size
            bounds = {"x": 0, "y": 0, "width": w, "height": h}
            node = None
        move = self._scroll_inside_bounds(
            bounds, params["direction"],
            distance=params.get("distance", 0.65),
            duration_ms=params.get("duration_ms", 400),
        )
        return {"direction": params["direction"], "container_id": node["id"] if node else None, **move}

    def _pick_scroll_container(self, snapshot, container_selector=None, target_node=None):
        auto = _auto()
        nodes = snapshot["nodes"]
        by_id, children_by_id = auto.build_index(nodes)
        if container_selector:
            match_node = auto.match_node
            matched = [n for n in nodes if match_node(n, container_selector, by_id, children_by_id) and n.get("bounds")]
            if matched:
                return matched[0]
        if target_node:
            cur = target_node.get("parent_id")
            seen = set()
            web_fallback = None
            while cur and cur not in seen:
                seen.add(cur)
                anc = by_id.get(cur)
                if not anc:
                    break
                role = anc.get("role")
                if (anc.get("properties", {}).get("scrollable") or role in ("scrollarea", "list")) and anc.get("bounds"):
                    return anc
                if web_fallback is None and role in ("webarea", "webview") and anc.get("bounds"):
                    web_fallback = anc
                cur = anc.get("parent_id")
            if web_fallback is not None:
                return web_fallback
        # Prefer the largest visible scrollable container (outermost screen scroller, not an inner calendar/card).
        scrollables = [
            n for n in nodes
            if (n.get("properties", {}).get("scrollable") or n.get("role") in ("scrollarea", "list", "webarea", "webview"))
            and n.get("visible") and n.get("bounds") and not n.get("occluded")
        ]
        if scrollables:
            return max(scrollables, key=lambda n: n["bounds"]["width"] * n["bounds"]["height"])
        # If a modal sheet/dialog is active, scroll within it rather than full screen.
        modals = [n for n in nodes if n.get("role") in ("sheet", "dialog", "popover") and n.get("bounds")]
        if modals:
            return max(modals, key=lambda n: n["bounds"]["width"] * n["bounds"]["height"])
        # On desktop, fall back to the active window bounds rather than scrolling empty desktop outside it.
        windows = [n for n in nodes if n.get("role") == "window" and n.get("visible") and n.get("bounds")]
        if windows:
            return max(windows, key=lambda n: n["bounds"]["width"] * n["bounds"]["height"])
        return None

    def _effective_scroll_bounds(self, snapshot, container=None, target_node=None):
        width, height = self.session.size
        screen_rect = {"x": 0, "y": 0, "width": width, "height": height}
        if not container or not container.get("bounds"):
            return screen_rect
        bounds = dict(container["bounds"])
        # Clip scroll containers (such as full-document AXWebArea) to their enclosing window bounds
        # so wheel/drag events always land inside the visible window.
        by_id, _ = _auto().build_index(snapshot["nodes"])
        cur = container.get("parent_id")
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            anc = by_id.get(cur)
            if not anc:
                break
            if anc.get("role") in ("window", "scrollarea", "sheet", "dialog", "popover") and anc.get("bounds"):
                ab = anc["bounds"]
                x1 = max(bounds["x"], ab["x"])
                y1 = max(bounds["y"], ab["y"])
                x2 = min(bounds["x"] + bounds["width"], ab["x"] + ab["width"])
                y2 = min(bounds["y"] + bounds["height"], ab["y"] + ab["height"])
                if x2 > x1 and y2 > y1:
                    bounds = {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}
            cur = anc.get("parent_id")
        return bounds

    @staticmethod
    def _tree_signature(snapshot):
        return hashlib.sha1(json.dumps(
            [(n.get("role"), n.get("label") or n.get("text") or n.get("name"),
              n.get("bounds"), n.get("raw_bounds"))
             for n in snapshot["nodes"]
             if n.get("visible") or n.get("raw_bounds") or n.get("bounds")],
            ensure_ascii=False,
        ).encode("utf-8")).hexdigest()

    def scroll_into_view(self, params):
        auto = _auto()
        selector = params["selector"]
        container_selector = params.get("container_selector")
        direction = params.get("direction", "auto")
        max_scrolls = params.get("max_scrolls", 12)
        step_distance = params.get("step_distance", 0.65)
        width, height = self.session.size
        scrolls = 0
        reversed_once = False
        moved_since_reverse = False
        reversed_retry_used = False
        cur_dir = "down" if direction == "auto" else direction
        snapshot = None

        while True:
            self.check_live()
            if snapshot is None:
                snapshot = self.observe_live_tree(include_hidden=True)
            matched, by_id, _ = self._select_matches(snapshot, selector)
            actionable = [n for n in matched if self._is_comfortably_in_view(n, by_id)]
            if actionable:
                return {
                    "found": True,
                    "scrolls": scrolls,
                    "node": actionable[0],
                    "nodes": actionable,
                    "snapshot_id": snapshot["snapshot_id"],
                }
            if scrolls >= max_scrolls:
                fallback = [n for n in matched if self._is_node_actionable_in_tree(n, by_id)]
                if fallback:
                    return {
                        "found": True,
                        "scrolls": scrolls,
                        "node": fallback[0],
                        "nodes": fallback,
                        "snapshot_id": snapshot["snapshot_id"],
                    }
                raise CommandError(
                    "element_not_found",
                    "Target element could not be scrolled into view within budget.",
                    404,
                    details={"selector": selector, "scrolls": scrolls, "snapshot_id": snapshot["snapshot_id"],
                             "matched_hidden": len(matched)},
                )
            target_hint = matched[0] if matched else None
            container = self._pick_scroll_container(snapshot, container_selector, target_hint)
            bounds = self._effective_scroll_bounds(snapshot, container, target_hint)
            v_left = max(0, bounds["x"])
            v_top = max(0, bounds["y"])
            v_right = min(width, bounds["x"] + bounds["width"])
            v_bottom = min(height, bounds["y"] + bounds["height"])
            target_point = None
            # If the node exists offscreen or partially clipped with raw_bounds or bounds, infer exact direction and alignment!
            rb = (target_hint.get("raw_bounds") or target_hint.get("bounds")) if target_hint else None
            if isinstance(rb, dict) and rb.get("width", 0) > 0 and rb.get("height", 0) > 0:
                target_point = (rb["x"] + rb["width"] // 2, rb["y"] + rb["height"] // 2)
                if direction == "auto" and not reversed_once:
                    if rb["y"] + rb["height"] <= v_top or (rb["y"] < v_top and rb["y"] + rb["height"] < v_bottom):
                        cur_dir = "up"
                    elif rb["y"] >= v_bottom or (rb["y"] + rb["height"] > v_bottom and rb["y"] > v_top):
                        cur_dir = "down"
                    elif rb["x"] + rb["width"] <= v_left or (rb["x"] < v_left and rb["x"] + rb["width"] < v_right):
                        cur_dir = "left"
                    elif rb["x"] >= v_right or (rb["x"] + rb["width"] > v_right and rb["x"] > v_left):
                        cur_dir = "right"

            sig_before = self._tree_signature(snapshot)
            self._scroll_inside_bounds(
                bounds, cur_dir, distance=step_distance, duration_ms=350, target_point=target_point,
            )
            scrolls += 1
            auto.time.sleep(0.18 if self._uses_wheel_scroll() else 0.15)
            after_snap = self.observe_live_tree(include_hidden=True, force_refresh=True)
            matched_after, by_id_after, _ = self._select_matches(after_snap, selector)
            actionable_after = [n for n in matched_after if self._is_comfortably_in_view(n, by_id_after)]
            if actionable_after:
                return {"found": True, "scrolls": scrolls, "node": actionable_after[0],
                        "nodes": actionable_after, "snapshot_id": after_snap["snapshot_id"]}
            sig_after = self._tree_signature(after_snap)
            if sig_after == sig_before:
                auto.time.sleep(0.15 if self._uses_wheel_scroll() else 0.20)
                self.check_live()
                after_snap = self.observe_live_tree(include_hidden=True, force_refresh=True)
                matched_after, by_id_after, _ = self._select_matches(after_snap, selector)
                actionable_after = [n for n in matched_after if self._is_comfortably_in_view(n, by_id_after)]
                if actionable_after:
                    return {"found": True, "scrolls": scrolls, "node": actionable_after[0],
                            "nodes": actionable_after, "snapshot_id": after_snap["snapshot_id"]}
                sig_after = self._tree_signature(after_snap)
            snapshot = after_snap
            if sig_after != sig_before:
                if reversed_once:
                    moved_since_reverse = True
                continue
            fallback = [n for n in matched_after if self._is_node_actionable_in_tree(n, by_id_after)]
            if fallback:
                return {"found": True, "scrolls": scrolls, "node": fallback[0],
                        "nodes": fallback, "snapshot_id": after_snap["snapshot_id"]}
            if direction == "auto" and not reversed_once:
                cur_dir = {"down": "up", "up": "down", "right": "left", "left": "right"}[cur_dir]
                reversed_once = True
                if not self._uses_wheel_scroll() and scrolls < max_scrolls:
                    # Allow Android 12+ Compose stretch overscroll / iOS bounce animation to
                    # settle before injecting the opposite-direction drag (#190).
                    auto.time.sleep(0.35)
            elif (
                direction == "auto"
                and reversed_once
                and not moved_since_reverse
                and not reversed_retry_used
                and scrolls < max_scrolls
                and not self._uses_wheel_scroll()
            ):
                # If the very first reversed drag was absorbed by lingering overscroll/spring
                # momentum or a slow software-rendered frame, settle once and retry (#190).
                reversed_retry_used = True
                auto.time.sleep(0.35)
                self.check_live()
                snapshot = self.observe_live_tree(include_hidden=True, force_refresh=True)
            else:
                raise CommandError(
                    "element_not_found",
                    "Reached scroll boundary without locating target element.",
                    404,
                    details={"selector": selector, "scrolls": scrolls, "reached_boundary": True,
                             "snapshot_id": after_snap["snapshot_id"]},
                )

    def scroll_to_boundary(self, name, params):
        auto = _auto()
        axis = params.get("direction", "vertical")
        scroll_dir = ("up" if name == "element.scroll_to_start" else "down") if axis == "vertical" else (
            "left" if name == "element.scroll_to_start" else "right"
        )
        max_scrolls = params.get("max_scrolls", 15)
        width, height = self.session.size
        if "ref" in params or "id" in params or "selector" in params:
            node, snap = self._resolve_target_node(params, require_actionable=False)
            bounds = self._effective_scroll_bounds(snap, node, node)
        else:
            snap = self.observe_live_tree()
            container = self._pick_scroll_container(snap)
            bounds = self._effective_scroll_bounds(snap, container)
        scrolls = 0
        reached = False
        before_sig = self._tree_signature(snap)
        for _ in range(max_scrolls):
            self.check_live()
            self._scroll_inside_bounds(bounds, scroll_dir, distance=0.75, duration_ms=300)
            scrolls += 1
            auto.time.sleep(0.15 if self._uses_wheel_scroll() else 0.12)
            after_sig = self._tree_signature(self.observe_live_tree(force_refresh=True))
            if after_sig == before_sig and not self._uses_wheel_scroll():
                auto.time.sleep(0.18)
                self.check_live()
                after_sig = self._tree_signature(self.observe_live_tree(force_refresh=True))
            if after_sig == before_sig:
                reached = True
                break
            before_sig = after_sig
        return {"direction": scroll_dir, "scrolls": scrolls, "reached_boundary": reached}

    def drag_element(self, params):
        # Validate both refs before live observation so resolving source never invalidates target_ref/id.
        saved_snapshot = self.snapshot
        node, src_snap = self._resolve_target_node(params, require_actionable=True)
        sx, sy, _ = self._clipped_center(node, src_snap)
        width, height = self.session.size
        if "target_selector" in params or "target_id" in params or "target_ref" in params:
            if "target_ref" in params:
                t_params = {"ref": params["target_ref"]}
            elif "target_selector" in params:
                t_params = {"selector": params["target_selector"]}
            else:
                base_snap_id = (
                    params.get("snapshot_id")
                    or (saved_snapshot["snapshot_id"] if isinstance(saved_snapshot, dict) else src_snap["snapshot_id"])
                )
                if isinstance(saved_snapshot, dict) and base_snap_id == saved_snapshot.get("snapshot_id"):
                    self.snapshot = saved_snapshot
                t_params = {"id": params["target_id"], "snapshot_id": base_snap_id}
            target_node, tgt_snap = self._resolve_target_node(t_params, require_actionable=True)
            ex, ey, _ = self._clipped_center(target_node, tgt_snap)
        elif "end_x" in params:
            ex, ey = params["end_x"], params["end_y"]
        else:
            ex = max(0, min(width - 1, sx + params.get("dx", 0)))
            ey = max(0, min(height - 1, sy + params.get("dy", 0)))
        drag_params = {
            "x": sx, "y": sy, "end_x": ex, "end_y": ey,
            "duration_ms": params.get("duration_ms", 500),
            "steps": params.get("steps", 40),
        }
        if "hold_ms" in params:
            drag_params["hold_ms"] = params["hold_ms"]
        return self.dispatch("pointer.drag", self._drag_params(drag_params))
