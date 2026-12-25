"""Standalone Linux AT-SPI2 accessibility tree walker and persistent worker (--atspi / --atspi-serve).

Extracted from `desktop_driver.py` so every Linux `--atspi-serve` / `--atspi` subprocess
imports only ~350 lines instead of the full cross-platform desktop driver monolith.
All public symbols are re-exported by `desktop_driver.py` for backwards compatibility.
"""

from collections import deque
import json
import os
import sys


def _box(x, y, width, height):
    return {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}


def _atspi_cache_mode(*, persistent=False):
    """Resolve effective AT-SPI2 cache policy ('default', 'none', or 'all').

    Persistent `--atspi-serve` workers run without a GLib MainLoop, so enabling
    `Atspi.Cache.ALL` freezes stale children and states across snapshots (#155, #156),
    while forcing `Atspi.Cache.NONE` on Java ATK Wrapper triggers synchronous D-Bus
    flooding/timeouts. Default to 'default' (leaving libatspi's mask untouched, matching
    proven v5.5.0 behavior) in persistent mode, keep 'all' for one-shot `--atspi`, and
    allow explicit override via `UI_TEST_LINUX_ATSPI_CACHE` (`default`/`none`/`all`).
    """
    raw = os.environ.get("UI_TEST_LINUX_ATSPI_CACHE", "auto").strip().lower()
    if raw in ("0", "none", "off", "false", "disabled"):
        return "none"
    if raw in ("1", "all", "on", "true", "enabled"):
        return "all"
    if raw == "default":
        return "default"
    return "default" if persistent else "all"


def _clear_atspi_cache(*objs):
    """Clear libatspi client-side caches on accessible roots/apps when supported."""
    for obj in objs:
        if obj is None:
            continue
        clear_fn = getattr(obj, "clear_cache", None)
        if callable(clear_fn):
            try:
                clear_fn()
            except Exception:
                pass


def _set_atspi_cache_mask(obj, mask):
    if obj is None or mask is None:
        return
    set_mask = getattr(obj, "set_cache_mask", None)
    if callable(set_mask):
        try:
            set_mask(mask)
        except Exception:
            pass


def _enable_atspi_bulk_cache(desktop, pyatspi_mod, *, persistent=False):
    """Configure AT-SPI2 client caching safely for one-shot vs persistent workers (#155, #156).

    In persistent `--atspi-serve` mode (no GLib MainLoop), never enable `Atspi.Cache.ALL`
    by default — leaving libatspi's default mask untouched avoids both stale cached trees
    (#155/#156) and D-Bus timeout storms under `Atspi.Cache.NONE` on Java ATK Wrapper.
    """
    try:
        atspi = getattr(pyatspi_mod, "Atspi", None)
        cache_cls = getattr(atspi, "Cache", None) if atspi is not None else None
        mode = _atspi_cache_mode(persistent=persistent)
        if mode == "default":
            return "default"
        if mode == "none":
            cache_none = getattr(cache_cls, "NONE", None) if cache_cls is not None else None
            _set_atspi_cache_mask(desktop, cache_none)
            return "none"
        if persistent:
            _clear_atspi_cache(desktop)
        cache_all = getattr(cache_cls, "ALL", None) if cache_cls is not None else None
        _set_atspi_cache_mask(desktop, cache_all)
        return "all"
    except Exception:
        return "default"


def _atspi_interfaces(item):
    """Return the AT-SPI interface set for *item*, or None when unavailable (e.g. unit mocks)."""
    getter = getattr(item, "get_interfaces", None)
    if not callable(getter):
        return None
    try:
        raw = getter()
    except Exception:
        return None
    if isinstance(raw, (list, tuple, set, frozenset)) and all(isinstance(x, str) for x in raw):
        return frozenset(raw)
    return None


def _child_at(parent, idx):
    """Fetch child *idx* directly via getChildAtIndex (avoiding pyatspi's extra get_child_count RPC)."""
    getter = getattr(parent, "getChildAtIndex", None)
    if callable(getter):
        return getter(idx)
    return parent[idx]


def _iter_children(parent, count=None):
    """Yield children of *parent* using a single childCount read when available."""
    if count is None:
        raw_count = getattr(parent, "childCount", None)
        if isinstance(raw_count, int):
            count = raw_count
        else:
            for child in parent:
                yield child
            return
    getter = getattr(parent, "getChildAtIndex", None)
    use_getter = callable(getter)
    for i in range(max(0, count)):
        try:
            child = getter(i) if use_getter else parent[i]
        except Exception:
            continue
        if child is not None:
            yield child


def _atspi_role_and_name(item, pyatspi_mod):
    """Read role enum once and resolve its role name in-process via Atspi.role_get_name when possible."""
    role_enum = item.getRole()
    atspi = getattr(pyatspi_mod, "Atspi", None)
    role_get_name = getattr(atspi, "role_get_name", None) if atspi is not None else None
    role_extended = getattr(pyatspi_mod, "ROLE_EXTENDED", None)
    if callable(role_get_name) and not isinstance(role_enum, str) and role_enum != role_extended:
        try:
            name = role_get_name(role_enum)
            if isinstance(name, str) and name:
                return role_enum, name
        except Exception:
            pass
    return role_enum, item.getRoleName()


def _collect_atspi_roots(desktop, pyatspi_mod, *, cache_mode, persistent=False):
    """Collect visible desktop root windows resiliently, keeping same-app popups alongside active windows."""
    atspi = getattr(pyatspi_mod, "Atspi", None)
    cache_cls = getattr(atspi, "Cache", None) if atspi is not None else None
    cache_none = getattr(cache_cls, "NONE", None) if cache_cls is not None else None

    # Entries: (window, state, app_key, app_name, toolkit_name)
    roots = []
    for app_idx, app in enumerate(_iter_children(desktop)):
        try:
            if cache_mode == "none":
                _set_atspi_cache_mask(app, cache_none)
            elif cache_mode == "all" and persistent:
                _clear_atspi_cache(app)
            app_name = ""
            toolkit_name = ""
            try:
                app_name = str(getattr(app, "name", "") or "")
            except Exception:
                pass
            try:
                toolkit_name = str(getattr(app, "toolkitName", "") or "")
            except Exception:
                pass
            for window in _iter_children(app):
                try:
                    wstate = window.getState()
                    if wstate.contains(pyatspi_mod.STATE_SHOWING):
                        roots.append((window, wstate, app_idx, app_name, toolkit_name))
                except Exception:
                    continue
        except Exception:
            continue

    active = []
    active_apps = set()
    for entry in roots:
        try:
            if entry[1].contains(pyatspi_mod.STATE_ACTIVE):
                active.append(entry)
                active_apps.add(entry[2])
        except Exception:
            continue
    if active:
        # Put STATE_ACTIVE windows first (preserving stable atspi:0.* root indices), then include
        # any other STATE_SHOWING windows from the same active app (e.g. X11 override-redirect popup
        # menus, combobox dropdowns, and non-active transient dialogs).
        active_set = {id(entry[0]) for entry in active}
        same_app_popups = [
            entry for entry in roots
            if entry[2] in active_apps and id(entry[0]) not in active_set
        ]
        roots = active + same_app_popups
    return roots


def linux_tree(limit=300, *, ref_store=None, persistent=False):
    import pyatspi

    limit = max(1, min(int(limit or 300), 2500))
    try:
        desktop = pyatspi.Registry.getDesktop(0)
        cache_mode = _enable_atspi_bulk_cache(desktop, pyatspi, persistent=persistent)
        roots = _collect_atspi_roots(desktop, pyatspi, cache_mode=cache_mode, persistent=persistent)
    except Exception:
        raise RuntimeError("Could not query the Linux accessibility bus") from None

    queue = deque(
        (str(i), item, wstate, app_name, toolkit_name)
        for i, (item, wstate, _app_idx, app_name, toolkit_name) in enumerate(roots)
    )
    nodes = []
    truncated = False
    click_action_names = {"click", "press", "activate", "toggle", "jump"}
    # Visit the editor and sibling controls before large nested menu trees.
    while queue and len(nodes) < limit:
        path, item, pre_state, app_name, toolkit_name = queue.popleft()
        try:
            state = pre_state if pre_state is not None else item.getState()
            role_enum, role = _atspi_role_and_name(item, pyatspi)
            protected = role_enum == pyatspi.ROLE_PASSWORD_TEXT
            ifaces = _atspi_interfaces(item) if cache_mode == "all" else None
            node_id = "atspi:" + path
            atspi_actions = []
            # Action names (e.g. "click", "activate") contain no secret text; collect them
            # even on ROLE_PASSWORD_TEXT so semantic focus/click works for JAW password fields (#68).
            if ifaces is None or "Action" in ifaces:
                try:
                    act_iface = item.queryAction()
                    n_act = min(int(getattr(act_iface, "nActions", 0) or 0), 16)
                    for ai in range(n_act):
                        aname = act_iface.getName(ai)
                        if aname:
                            atspi_actions.append(str(aname))
                except Exception:
                    pass
            visible = state.contains(pyatspi.STATE_SHOWING)
            values = {
                "id": node_id, "role": role, "name": "" if protected else (item.name or "")[:512],
                "parent_id": "atspi:" + path.rsplit(".", 1)[0] if "." in path else None,
                "text": "", "enabled": state.contains(pyatspi.STATE_ENABLED),
                "visible": visible, "bounds": None,
                "properties": {
                    "focused": state.contains(pyatspi.STATE_FOCUSED),
                    "selected": state.contains(pyatspi.STATE_SELECTED),
                    "checked": state.contains(pyatspi.STATE_CHECKED),
                    "editable": state.contains(pyatspi.STATE_EDITABLE),
                    "password": protected,
                },
            }
            if app_name:
                values["owner_app"] = app_name[:256]
            if atspi_actions:
                values["actions"] = atspi_actions
                if any(a.lower() in click_action_names for a in atspi_actions):
                    values["properties"]["clickable"] = True
            native_meta = {}
            if toolkit_name:
                native_meta["toolkit"] = toolkit_name[:128]
            if atspi_actions:
                native_meta["atspi_actions"] = atspi_actions
            if native_meta:
                values["native"] = native_meta
            if visible and (ifaces is None or "Component" in ifaces):
                try:
                    rect = item.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                    if rect.width > 0 and rect.height > 0:
                        values["bounds"] = _box(rect.x, rect.y, rect.width, rect.height)
                except Exception:
                    pass
            if not protected:
                if ifaces is None or "Text" in ifaces:
                    try:
                        component = item.queryText()
                        char_count = int(component.characterCount or 0)
                        if char_count > 0:
                            values["text"] = component.getText(0, min(char_count, 2048))
                    except Exception:
                        pass
                room = limit - len(nodes) - len(queue) - 1
                if room > 0 or not truncated:
                    total_children = int(item.childCount or 0)
                    count = min(max(0, room), total_children)
                    truncated = truncated or count < total_children
                    if count > 0:
                        getter = getattr(item, "getChildAtIndex", None)
                        use_getter = callable(getter)
                        for i in range(count):
                            try:
                                child = getter(i) if use_getter else item[i]
                            except Exception:
                                continue
                            if child is not None:
                                queue.append((f"{path}.{i}", child, None, app_name, toolkit_name))
            if ref_store is not None:
                ref_store[node_id] = item
            nodes.append(values)
        except Exception:
            # A dynamic application can remove a node while the tree is being read.
            continue
    return {"nodes": nodes, "truncated": truncated or bool(queue)}


def _linux_atspi_perform_action(item, action_name="click"):
    if item is None:
        return {"ok": False, "error": "node_not_found"}
    want = str(action_name or "click").strip().lower()
    if want == "focus":
        try:
            comp = item.queryComponent()
            if comp is not None and bool(comp.grabFocus()):
                return {"ok": True, "action": "focus"}
        except Exception:
            pass
    try:
        act = item.queryAction()
        n = min(int(getattr(act, "nActions", 0) or 0), 32)
    except Exception:
        return {"ok": False, "error": "no_action_interface"}
    fallback_order = ("click", "press", "activate", "toggle", "jump")
    chosen_idx = None
    chosen_name = None
    names = []
    for idx in range(n):
        try:
            nm = str(act.getName(idx) or "")
        except Exception:
            nm = ""
        names.append((idx, nm))
        if nm.strip().lower() == want:
            chosen_idx, chosen_name = idx, nm
            break
    if chosen_idx is None:
        for cand in fallback_order:
            for idx, nm in names:
                if nm.strip().lower() == cand:
                    chosen_idx, chosen_name = idx, nm
                    break
            if chosen_idx is not None:
                break
    if chosen_idx is None:
        return {"ok": False, "error": "action_not_found"}
    try:
        ok = bool(act.doAction(chosen_idx))
        return {"ok": ok, "action": chosen_name}
    except Exception:
        return {"ok": False, "error": "do_action_failed"}


def _linux_resolve_node_by_path(node_id, *, persistent=False):
    import pyatspi

    raw = str(node_id or "").removeprefix("atspi:")
    parts = [int(p) for p in raw.split(".") if p.isdigit()]
    if not parts:
        return None
    try:
        desktop = pyatspi.Registry.getDesktop(0)
        cache_mode = _enable_atspi_bulk_cache(desktop, pyatspi, persistent=persistent)
        roots = _collect_atspi_roots(desktop, pyatspi, cache_mode=cache_mode, persistent=persistent)
    except Exception:
        return None
    if parts[0] >= len(roots):
        return None
    cur = roots[parts[0]][0]
    for idx in parts[1:]:
        try:
            if idx >= int(cur.childCount or 0):
                return None
            cur = _child_at(cur, idx)
            if cur is None:
                return None
        except Exception:
            return None
    return cur


def linux_tree_serve():
    import pyatspi  # noqa: F401 - warm import once for persistent worker

    last_refs = {}
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    for line in sys.stdin:
        cmd = line.strip()
        if not cmd:
            continue
        if cmd == "QUIT":
            break
        parts = cmd.split()
        if parts[0] == "DO_ACTION" and len(parts) >= 2:
            node_id = parts[1]
            action_name = parts[2] if len(parts) >= 3 else "click"
            item = last_refs.get(node_id)
            if item is None:
                item = _linux_resolve_node_by_path(node_id, persistent=True)
            try:
                payload = _linux_atspi_perform_action(item, action_name)
                payload["node_id"] = node_id
            except Exception:
                payload = {"ok": False, "error": "do_action_exception", "node_id": node_id}
            sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n")
            sys.stdout.flush()
            continue
        limit = 300
        if len(parts) >= 2 and parts[0] == "SNAPSHOT" and parts[1].isdigit():
            limit = int(parts[1])
        try:
            last_refs.clear()
            payload = linux_tree(limit=limit, ref_store=last_refs, persistent=True)
        except Exception:
            payload = {"nodes": [], "truncated": False}
        sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--atspi"]:
        lim = int(sys.argv[2]) if len(sys.argv) >= 3 and sys.argv[2].isdigit() else 300
        print(json.dumps(linux_tree(limit=lim), ensure_ascii=True))
    elif sys.argv[1:] == ["--atspi-serve"]:
        linux_tree_serve()
    else:
        sys.exit("Expected --atspi [limit] or --atspi-serve")
