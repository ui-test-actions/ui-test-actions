"""Modal, alert, sheet, and popover inspection and handling mixin for Automation."""

from collections import deque
import sys

from contract import CommandError


def _auto():
    mod = sys.modules.get("automation")
    if mod is None:
        import automation as mod
    return mod


_ACCEPT_LABELS = ("Allow", "While using the app", "Only this time", "Allow While Using App",
                  "Allow Once", "OK", "Ok", "Confirm", "Continue", "Done", "Accept", "Yes")
_DENY_LABELS = ("Don't allow", "Don’t allow", "Don't Allow", "Don’t Allow", "Deny", "Cancel",
                "Not Now", "Dismiss", "Close", "No")
# Android AlertDialog (platform, AppCompat and Material) lays its buttons out with these framework ids (#95).
_ANDROID_DIALOG_BUTTONS = {"android:id/button1": "positive", "android:id/button2": "negative",
                           "android:id/button3": "neutral"}
_ANDROID_DIALOG_MARKERS = ("/alertTitle", "/parentPanel", "/buttonPanel", "android:id/message")


class AutomationAlertsMixin:
    ALERT_MESSAGE_LIMIT = 2048

    @staticmethod
    def _rect_contains_point(rect, x, y, *, pad=0):
        if not isinstance(rect, dict):
            return False
        rx, ry = rect.get("x", 0), rect.get("y", 0)
        rw, rh = rect.get("width", 0), rect.get("height", 0)
        if rw <= 0 or rh <= 0:
            return False
        return (rx - pad) <= x <= (rx + rw + pad) and (ry - pad) <= y <= (ry + rh + pad)

    @staticmethod
    def _is_fullscreen_backdrop(rect, w, h):
        if not isinstance(rect, dict) or w <= 0 or h <= 0:
            return False
        return rect.get("width", 0) >= int(w * 0.92) and rect.get("height", 0) >= int(h * 0.92)

    def _compute_safe_outside_tap_point(self, surface_bounds, scope_nodes):
        """Choose an outside-tap coordinate in the dimmed backdrop that avoids all modal content and iOS system chrome."""
        unified_label = _auto().unified_label
        w, h = self.session.size
        if not surface_bounds or w <= 0 or h <= 0:
            return None

        # Collect forbidden rects for all visible non-backdrop modal/content nodes.
        forbidden = []
        if not self._is_fullscreen_backdrop(surface_bounds, w, h):
            forbidden.append(surface_bounds)
        content_roles = {
            "button", "menuitem", "listitem", "cell", "text", "statictext", "heading",
            "textbox", "image", "switch", "checkbox", "radio", "slider", "tab", "link",
            "alert", "dialog", "popover", "sheet", "scrollarea", "list",
        }
        for n in scope_nodes:
            if not n.get("visible", True):
                continue
            b = n.get("bounds")
            if not isinstance(b, dict) or b.get("width", 0) <= 0 or b.get("height", 0) <= 0:
                continue
            if self._is_fullscreen_backdrop(b, w, h):
                continue
            lbl_low = unified_label(n.get("label"), n.get("name"), n.get("text")).strip().lower()
            if lbl_low in ("dismiss popup", "popoverdismissregion"):
                continue
            if n.get("role") in content_roles or n.get("properties", {}).get("clickable"):
                forbidden.append(b)

        def _is_safe(px, py):
            if not (8 <= px <= w - 8 and 8 <= py <= h - 8):
                return False
            return not any(self._rect_contains_point(r, px, py, pad=12) for r in forbidden)

        is_ios = getattr(self.session, "target", None) == "ios"
        safe_top = (68 if h >= 700 else 28) if is_ios else 16
        safe_bottom = h - (36 if is_ios and h >= 700 else 16)

        bx, by = surface_bounds["x"], surface_bounds["y"]
        bw, bh = surface_bounds["width"], surface_bounds["height"]
        candidates = []

        # 1. Above the modal surface: prefer the upper dimmed backdrop (safely below iOS Dynamic Island/status bar,
        #    well above where an expanded UIActivityViewController/sheet places its action rows).
        if by > safe_top + 12:
            preferred_y = min(by - 24, max(safe_top + 16, int(h * 0.11)))
            y_options = [preferred_y, safe_top + 14, max(safe_top + 8, by - 32)]
            x_options = [w // 2, max(24, int(w * 0.15)), min(w - 24, int(w * 0.85))]
            for cy in y_options:
                if safe_top <= cy < by:
                    for cx in x_options:
                        candidates.append((cx, cy))

        # 2. Left of the modal surface (e.g. iPad popovers).
        if bx > 40:
            for cx in (max(16, min(bx - 24, int(w * 0.08))), max(16, bx // 2)):
                for cy in (max(safe_top + 16, h // 2), max(safe_top + 16, int(h * 0.25))):
                    candidates.append((cx, cy))

        # 3. Right of the modal surface.
        if bx + bw < w - 40:
            right_edge = bx + bw
            for cx in (min(w - 16, max(right_edge + 24, int(w * 0.92))), min(w - 16, (right_edge + w) // 2)):
                for cy in (max(safe_top + 16, h // 2), max(safe_top + 16, int(h * 0.25))):
                    candidates.append((cx, cy))

        # 4. Below the modal surface.
        if by + bh < safe_bottom - 24:
            bottom_edge = by + bh
            for cy in (min(safe_bottom - 8, bottom_edge + 28), min(safe_bottom - 8, (bottom_edge + safe_bottom) // 2)):
                candidates.append((w // 2, cy))

        for cx, cy in candidates:
            if _is_safe(cx, cy):
                return {"x": int(cx), "y": int(cy)}
        return None

    def _inspect_alert(self):
        auto = _auto()
        normalize_desktop_role = auto.normalize_desktop_role
        unified_label = auto.unified_label
        android_dialog_buttons = auto._ANDROID_DIALOG_BUTTONS
        snapshot = self.observe_live_tree(scope="all")
        nodes = snapshot["nodes"]
        windows = snapshot.get("windows", [])
        by_id, children_by_id = self._snapshot_index(snapshot)
        desktop = getattr(self.session, "target", None) in ("linux", "windows", "macos")

        def _role(n):
            # AT-SPI trees keep native role names ("label", "push button"); compare canonical ones. A name that
            # is already canonical stays (UI Automation's static "text" is not the AT-SPI "text" entry).
            role = n.get("role")
            if not desktop or role in ("text", "heading", "button", "menuitem", "alert", "dialog", "sheet", "popover"):
                return role
            return normalize_desktop_role(role)

        desktop_target = getattr(self.session, "target", None) in ("linux", "windows", "macos")

        def _is_modal_node(n):
            return (
                (_role(n) in ("alert", "popover", "sheet", "dialog")
                 or n.get("properties", {}).get("modal") is True
                 # macOS names system prompt windows (UserNotificationCenter) "alert".
                 or (desktop_target and _role(n) == "window"
                     and str(n.get("label") or n.get("name") or "").strip().lower() == "alert"))
                and not n.get("occluded")
            )

        modal_nodes = [n for n in nodes if _is_modal_node(n)]
        modal_win = next((w for w in reversed(windows) if w.get("modal")), None)
        modal_node = None
        if modal_nodes:
            # Prefer the outermost modal node in the top-most modal window so inner sub-containers
            # (like iOS 26 UIActivityViewController's lower section) do not hide header Close buttons
            # or under-report the full modal bounding box.
            target_win_id = modal_nodes[-1].get("window_id")
            same_win = [n for n in modal_nodes if n.get("window_id") == target_win_id]
            same_win_ids = {n["id"] for n in same_win}
            outermost = []
            for cand in same_win:
                cur_p = cand.get("parent_id")
                has_modal_anc = False
                seen_anc = set()
                while cur_p and cur_p not in seen_anc:
                    seen_anc.add(cur_p)
                    if cur_p in same_win_ids:
                        has_modal_anc = True
                        break
                    pnode = by_id.get(cur_p)
                    cur_p = pnode.get("parent_id") if pnode else None
                if not has_modal_anc:
                    outermost.append(cand)
            modal_node = outermost[-1] if outermost else same_win[-1]

        inferred_dialog = False
        w, h = self.session.size
        if not modal_node and not modal_win and getattr(self.session, "target", None) == "android":
            modal_node = self._android_alert_dialog_root(nodes, by_id)
            inferred_dialog = modal_node is not None
        # A floating root means a dialog over a phone screen. On a desktop every window that is not maximized
        # floats, so the Settings window was reported as a dialog (macOS report D10). Desktop modals are marked
        # by role or `properties.modal` instead.
        desktop = getattr(self.session, "target", None) in ("linux", "windows", "macos")
        if not modal_node and not modal_win and nodes and w > 0 and h > 0 and not desktop:
            root_b = nodes[0].get("bounds")
            if (
                root_b and root_b["x"] >= 20 and root_b["y"] >= 40
                and root_b["width"] <= int(w * 0.92) and root_b["height"] <= int(h * 0.85)
                and any(n.get("role") == "button" or n.get("properties", {}).get("clickable") for n in nodes)
            ):
                modal_node = nodes[0]
                inferred_dialog = True
        if not modal_node and not modal_win:
            return {"present": False, "snapshot_id": snapshot["snapshot_id"]}

        # Collect scope_nodes from modal_node descendants plus any visible non-occluded nodes
        # in active remote/modal windows (e.g. UIActivityViewController's remote share host).
        scope_nodes = []
        seen_scope = set()
        if modal_node:
            queue = deque([modal_node])
            while queue:
                cur = queue.popleft()
                if cur["id"] in seen_scope:
                    continue
                seen_scope.add(cur["id"])
                scope_nodes.append(cur)
                queue.extend(children_by_id.get(cur["id"], ()))
            remote_modal_win_ids = {
                win["id"] for win in windows
                if (win.get("is_remote") or win.get("modal")) and str(win.get("id", "")).startswith("ios:win:")
            }
            if remote_modal_win_ids:
                for n in nodes:
                    if n["id"] not in seen_scope and n.get("window_id") in remote_modal_win_ids and not n.get("occluded"):
                        seen_scope.add(n["id"])
                        scope_nodes.append(n)
        else:
            scope_nodes = [n for n in nodes if not n.get("occluded")]

        def _button_label(node):
            lbl = unified_label(node.get("label"), node.get("name"), node.get("text"))
            if lbl:
                return lbl
            # Derive label from descendant text nodes (e.g. Jetpack Compose Material3 Button { Text("Ok") })
            parts = []
            q = deque(children_by_id.get(node["id"], ()))
            visited = set()
            while q:
                c = q.popleft()
                if c["id"] in visited:
                    continue
                visited.add(c["id"])
                cl = unified_label(c.get("label"), c.get("name"), c.get("text"))
                if cl:
                    parts.append(cl)
                q.extend(children_by_id.get(c["id"], ()))
            return " ".join(parts).strip()

        buttons = []
        seen_btn_labels = set()
        for n in scope_nodes:
            if not (_role(n) in ("button", "menuitem") or n.get("properties", {}).get("clickable")):
                continue
            if not n.get("visible"):
                continue
            lbl = _button_label(n)
            if not lbl:
                continue
            key = (lbl, (n.get("bounds") or {}).get("x"), (n.get("bounds") or {}).get("y"))
            if key in seen_btn_labels:
                continue
            seen_btn_labels.add(key)
            button = {
                "id": n["id"], "label": lbl,
                "enabled": n.get("enabled", True), "bounds": n.get("bounds"),
            }
            if n.get("resource_id") in android_dialog_buttons:
                button["kind"] = android_dialog_buttons[n["resource_id"]]
            buttons.append(button)
        btn_label_set = {b["label"] for b in buttons}
        texts = []
        seen_texts = set()
        for n in scope_nodes:
            if _role(n) not in ("text", "statictext", "heading") or not n.get("visible"):
                continue
            txt = unified_label(n.get("label"), n.get("name"), n.get("text"))
            if not txt or txt in btn_label_set or txt in seen_texts:
                continue
            seen_texts.add(txt)
            texts.append(txt)
        kind = ("dialog" if inferred_dialog else (_role(modal_node) if modal_node else None)) or (modal_win.get("type") if modal_win else "alert")
        if not desktop and kind == "group":
            # An iOS presented layer (a UIKit page sheet) is a plain group flagged modal (iOS report D5).
            kind = "sheet"
        if desktop and modal_node and not inferred_dialog:
            # A desktop message box names itself ("Save File") and holds its message in a label.
            own = unified_label(modal_node.get("label"), modal_node.get("name"), modal_node.get("text"))
            if (own and own not in texts and own not in btn_label_set
                    and own.strip().lower() not in ("alert", "dialog", "window")):
                texts.insert(0, own)
        has_cancel = any(b["label"].lower() in ("cancel", "dismiss", "close", "dismiss popup") for b in buttons)

        # Compute union bounds across modal_node, modal_win, and all visible non-backdrop modal content
        # so outside_tap_point never lands inside an expanded or sibling sheet/popover region.
        base_bounds = (modal_node.get("bounds") if modal_node else None) or (modal_win.get("bounds") if modal_win else None)
        union_rects = []
        for candidate_rect in (
            modal_node.get("bounds") if modal_node else None,
            modal_win.get("bounds") if modal_win else None,
        ):
            if isinstance(candidate_rect, dict) and candidate_rect.get("width", 0) > 0 and candidate_rect.get("height", 0) > 0:
                if not self._is_fullscreen_backdrop(candidate_rect, w, h):
                    union_rects.append(candidate_rect)
        for n in scope_nodes:
            if not n.get("visible", True):
                continue
            nb = n.get("bounds")
            if not isinstance(nb, dict) or nb.get("width", 0) <= 0 or nb.get("height", 0) <= 0:
                continue
            if self._is_fullscreen_backdrop(nb, w, h):
                continue
            lbl_low = unified_label(n.get("label"), n.get("name"), n.get("text")).strip().lower()
            if lbl_low in ("dismiss popup", "popoverdismissregion"):
                continue
            if n.get("role") in ("button", "menuitem", "listitem", "cell", "text", "statictext", "heading",
                                 "alert", "dialog", "popover", "sheet") or n.get("properties", {}).get("clickable"):
                union_rects.append(nb)
        if union_rects:
            min_x = min(r["x"] for r in union_rects)
            min_y = min(r["y"] for r in union_rects)
            max_x = max(r["x"] + r["width"] for r in union_rects)
            max_y = max(r["y"] + r["height"] for r in union_rects)
            bounds = {"x": min_x, "y": min_y, "width": max_x - min_x, "height": max_y - min_y}
        else:
            bounds = base_bounds

        outside = self._compute_safe_outside_tap_point(bounds, scope_nodes)
        return {
            "present": True,
            "type": kind,
            "title": texts[0] if texts else (modal_win.get("title") if modal_win else ""),
            # A sheet can hold a whole list (467 rows in Wikipedia's language picker): keep the message bounded.
            "message": " ".join(texts[1:])[:self.ALERT_MESSAGE_LIMIT] if len(texts) > 1 else "",
            "buttons": buttons,
            "has_cancel": has_cancel,
            "modal_cancel": "present" if has_cancel else "absent",
            "dismissible_by_outside_tap": kind in ("popover", "sheet") and outside is not None,
            "outside_tap_point": outside,
            "bounds": bounds,
            "window_id": (modal_node.get("window_id") if modal_node else None) or (modal_win.get("id") if modal_win else None),
            "owner_app": (modal_node.get("owner_app") if modal_node else "") or (modal_win.get("owner_app") if modal_win else ""),
            "snapshot_id": snapshot["snapshot_id"],
        }

    @staticmethod
    def _android_alert_dialog_root(nodes, by_id):
        """The root of an app-drawn Android AlertDialog, or None.

        Android draws an app's AlertDialog in an ordinary application window, so neither the window type nor a
        node role marks it modal. Its layout does: framework button ids android:id/button1..3 next to the
        dialog's title, message or panel ids, in one window. Bottom sheets and in-page buttons use app ids.
        """
        auto = _auto()
        android_dialog_buttons = auto._ANDROID_DIALOG_BUTTONS
        android_dialog_markers = auto._ANDROID_DIALOG_MARKERS
        buttons = [n for n in nodes if n.get("resource_id") in android_dialog_buttons
                   and n.get("visible", True) and not n.get("occluded")]
        if not buttons:
            return None
        window_id = buttons[-1].get("window_id")
        if not any(n.get("window_id") == window_id and str(n.get("resource_id") or "").endswith(android_dialog_markers)
                   for n in nodes):
            return None
        root, seen = buttons[-1], set()
        while root.get("parent_id") and root["parent_id"] not in seen:
            seen.add(root["parent_id"])
            parent = by_id.get(root["parent_id"])
            if parent is None or parent.get("window_id") != window_id:
                break
            root = parent
        return root

    def handle_alert(self, name, params):
        auto = _auto()
        info = self._inspect_alert()
        if name == "alert.present":
            return info
        timeout_ms = int(params.get("timeout_ms") or 0)
        if not info["present"] and timeout_ms > 0:
            deadline = auto.time.monotonic() + (timeout_ms / 1000.0)
            while not info["present"] and auto.time.monotonic() < deadline:
                self.check_live()
                rem = deadline - auto.time.monotonic()
                if rem <= 0:
                    break
                auto.time.sleep(min(0.15, rem))
                info = self._inspect_alert()
        if not info["present"]:
            raise CommandError("element_not_found", "No active alert, popover, or modal sheet was found.", 404,
                               details={"snapshot_id": info["snapshot_id"]})
        buttons = info.get("buttons", [])
        chosen = None
        explicit = params.get("label")
        if explicit:
            exact_matches = [b for b in buttons if b["label"] == explicit]
            sub_matches = [b for b in buttons if b["label"] != explicit and explicit.lower() in b["label"].lower()]
            label_matches = exact_matches + sub_matches
            enabled_matches = [b for b in label_matches if b.get("enabled", True)]
            if enabled_matches:
                chosen = enabled_matches[0]
            elif label_matches:
                raise CommandError(
                    "element_not_actionable",
                    f"The matching alert button {label_matches[0]['label']!r} is disabled.",
                    422,
                    details={"label": label_matches[0]["label"], "reason": "disabled"},
                )
        elif name == "alert.accept":
            for cand in auto._ACCEPT_LABELS:
                chosen = next((b for b in buttons if b["label"].lower() == cand.lower() and b["enabled"]), None)
                if chosen:
                    break
        elif name == "alert.deny":
            for cand in auto._DENY_LABELS:
                chosen = next((b for b in buttons if b["label"].lower() == cand.lower() and b["enabled"]), None)
                if chosen:
                    break
        if chosen is None and not explicit and name in ("alert.accept", "alert.deny"):
            # An Android AlertDialog names its buttons in the app's words ("EXIT", "Later"); its framework ids
            # still say which one is positive and which negative.
            kind = "positive" if name == "alert.accept" else "negative"
            chosen = next((b for b in buttons if b.get("kind") == kind and b["enabled"]), None)
        elif name == "alert.dismiss" and chosen is None and not explicit:
            for cand in ("Cancel", "Close", "Dismiss", "Done", "Dismiss popup"):
                chosen = next((b for b in buttons if b["label"].lower() == cand.lower() and b["enabled"]), None)
                if chosen:
                    break
            if chosen is None:
                chosen = next((b for b in buttons if b.get("kind") == "negative" and b["enabled"]), None)
            if chosen is None and info.get("outside_tap_point"):
                pt = info["outside_tap_point"]
                self.dispatch("pointer.click", {"x": pt["x"], "y": pt["y"]})
                auto.time.sleep(0.35)
                after = self._inspect_alert()
                out = {"dismissed": not after["present"], "method": "outside_tap", "point": pt}
                if after["present"]:
                    out["remaining_modal"] = {
                        "type": after.get("type"),
                        "title": after.get("title"),
                        "owner_app": after.get("owner_app"),
                    }
                return out

        if chosen and isinstance(chosen.get("bounds"), dict):
            b = chosen["bounds"]
            bw, bh = int(b.get("width") or 0), int(b.get("height") or 0)
            if bw > 0 and bh > 0:
                x1, y1 = int(b.get("x") or 0), int(b.get("y") or 0)
                x2, y2 = x1 + bw, y1 + bh
                vw, vh = getattr(self.session, "size", (0, 0)) or (0, 0)
                if vw > 0 and vh > 0:
                    cx1, cy1 = max(0, x1), max(0, y1)
                    cx2, cy2 = min(vw, x2), min(vh, y2)
                    if cx2 <= cx1 or cy2 <= cy1:
                        raise CommandError(
                            "element_not_actionable",
                            f"The matching alert button {chosen['label']!r} lies outside the viewport.",
                            422,
                            details={"label": chosen["label"], "reason": "offscreen"},
                        )
                    x1, y1, x2, y2 = cx1, cy1, cx2, cy2
                click_params = {"x": (x1 + x2) // 2, "y": (y1 + y2) // 2}
                if getattr(self.driver, "supports_semantic_click_target", False):
                    click_params["_target"] = {
                        "role": "button",
                        "label": chosen["label"],
                        "identifier": "",
                        "owner_app": info.get("owner_app") or "",
                        "bounds": dict(b),
                        "in_modal": True,
                    }
                click_res = self.dispatch("pointer.click", click_params)
                auto.time.sleep(0.25)
                after = self._inspect_alert()
                out = {"handled": True, "dismissed": not after["present"], "button": chosen["label"]}
                if isinstance(click_res, dict):
                    for k in ("injected_touch_sequences", "dispatch_method"):
                        if k in click_res:
                            out[k] = click_res[k]
                return out
        raise CommandError("element_not_found", "Could not find a matching actionable alert button.", 404,
                           details={"buttons": [b["label"] for b in buttons], "has_cancel": info["has_cancel"]})
