"""Token-efficient compact snapshots, stable element refs, and keyed structural snapshot diffs."""

from __future__ import annotations

from collections import OrderedDict, deque
import copy
import re
import secrets
import threading
import unicodedata

from semantics import build_index, match_node, unified_label


# Invisible BiDi & zero-width formatting characters injected by OS pickers/RTL renderers
_INVISIBLE_FORMAT_RE = re.compile(r"[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")
_GENERIC_RES_ID_RE = re.compile(r"^[A-Za-z0-9_.]+:id/[A-Za-z0-9_.-]+$")

INTERACTIVE_ROLES = frozenset({
    "button", "switch", "checkbox", "radio", "slider", "tab", "textbox",
    "menuitem", "combobox", "link", "chip",
    # Desktop drivers keep native role names: macOS menu bar items and popup buttons, Windows MSAA controls.
    "menubaritem", "popupbutton", "radiobutton", "tabitem", "splitbutton", "menubutton",
})
SCROLL_ROLES = frozenset({"scrollarea", "list", "webview"})
STRUCTURAL_CONTAINER_ROLES = frozenset({
    "view", "group", "framelayout", "linearlayout", "relativelayout",
    "constraintlayout", "composeview", "viewgroup", "panel", "window",
})
SEMANTIC_TEXT_ROLES = frozenset({"text", "heading", "alert", "dialog", "sheet", "popover", "progress"})

REF_PATTERN = re.compile(r"^@?e(\d+)(?:-s(\d+))?$")


_CLEAN_ASCII_RE = re.compile(r"^[!-~]+(?: [!-~]+)*$")


def clean_text(value: str | None) -> str:
    """NFC-normalize and strip invisible BiDi/control marks while preserving visible Arabic/Unicode/RTL."""
    if not isinstance(value, str) or not value:
        return ""
    if value.isascii():
        if _CLEAN_ASCII_RE.match(value):
            return value
        text = _CTRL_RE.sub(" ", value)
        return _WS_RE.sub(" ", text).strip()
    text = unicodedata.normalize("NFC", value)
    text = _INVISIBLE_FORMAT_RE.sub("", text)
    text = _CTRL_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def truncate_graphemes(text: str, max_clusters: int) -> str:
    """Truncate text without splitting combining marks (Arabic harakat/accents) or surrogate/ZWJ clusters."""
    if max_clusters <= 0 or not text:
        return ""
    if len(text) <= max_clusters:
        return text
    clusters = []
    current = []
    for ch in text:
        cat = unicodedata.category(ch)
        is_ext = cat in ("Mn", "Mc", "Me") or ch in ("\u200d", "\ufe0f", "\ufe0e")
        if current and (is_ext or current[-1] == "\u200d"):
            current.append(ch)
        else:
            if current:
                clusters.append("".join(current))
                if len(clusters) >= max_clusters:
                    break
            current = [ch]
    if current and len(clusters) < max_clusters:
        clusters.append("".join(current))
    if len(clusters) < max_clusters:
        return "".join(clusters)
    joined = "".join(clusters)
    if len(joined) < len(text):
        return joined.rstrip() + "…"
    return joined


def parse_ref(ref_str: str) -> tuple[str, int | None]:
    """Parse `@e12` or `@e12-s42` into (`@e12`, generation_or_None)."""
    if not isinstance(ref_str, str):
        raise ValueError("Element ref must be a string.")
    m = REF_PATTERN.fullmatch(ref_str.strip())
    if not m:
        raise ValueError(f"Invalid element ref '{ref_str}'; expected '@e<N>' or '@e<N>-s<G>'.")
    body = f"@e{int(m[1])}"
    gen = int(m[2]) if m[2] is not None else None
    return body, gen


def _is_interactive(node: dict) -> bool:
    props = node.get("properties") or {}
    role = node.get("role") or ""
    return bool(
        role in INTERACTIVE_ROLES
        or props.get("clickable")
        or props.get("editable")
        or props.get("checkable")
        or props.get("adjustable")
        or props.get("focusable") and role not in STRUCTURAL_CONTAINER_ROLES
    )


def _is_ref_eligible(node: dict, ref_all: bool = False) -> bool:
    if ref_all:
        return True
    props = node.get("properties") or {}
    role = node.get("role") or ""
    return bool(
        _is_interactive(node)
        or role in SCROLL_ROLES
        or props.get("scrollable")
        or props.get("focused")
    )


def _node_label_cleaned(node: dict) -> str:
    raw = unified_label(node.get("label"), node.get("name"), node.get("text"))
    return clean_text(raw)


def _subtree_labels(
    root_node: dict,
    children_by_id: dict,
    label_cache: dict[str, str],
    desc_cache: dict[str, tuple[str, ...]],
) -> tuple[str, ...]:
    rid = root_node["id"]
    cached = desc_cache.get(rid)
    if cached is not None:
        return cached
    stack: list[tuple[dict, bool]] = [(root_node, False)]
    visiting: set[str] = set()
    while stack:
        cur, expanded = stack.pop()
        cid = cur["id"]
        if cid in desc_cache:
            continue
        if expanded:
            visiting.discard(cid)
            lbl = label_cache.get(cid)
            if lbl is None:
                lbl = _node_label_cleaned(cur)
                label_cache[cid] = lbl
            parts: list[str] = []
            if lbl and not _GENERIC_RES_ID_RE.fullmatch(lbl):
                parts.append(lbl)
            for ch in children_by_id.get(cid, ()):
                ch_lbls = desc_cache.get(ch["id"])
                if ch_lbls:
                    parts.extend(ch_lbls)
            desc_cache[cid] = tuple(parts)
        else:
            if cid in visiting:
                continue
            visiting.add(cid)
            stack.append((cur, True))
            for ch in reversed(children_by_id.get(cid, ())):
                ch_id = ch["id"]
                if ch_id not in desc_cache and ch_id not in visiting:
                    stack.append((ch, False))
    return desc_cache.get(rid, ())


def _collect_descendant_labels(
    node_id: str,
    children_by_id: dict,
    label_cache: dict[str, str] | None = None,
    desc_cache: dict[str, tuple[str, ...]] | None = None,
) -> list[str]:
    if desc_cache is not None:
        lcache = label_cache if label_cache is not None else {}
        out: list[str] = []
        seen_direct: set[str] = {node_id}
        for ch in children_by_id.get(node_id, ()):
            cid = ch["id"]
            if cid in seen_direct:
                continue
            seen_direct.add(cid)
            out.extend(_subtree_labels(ch, children_by_id, lcache, desc_cache))
        return out
    out = []
    stack = list(reversed(children_by_id.get(node_id, ())))
    seen = set()
    while stack:
        cur = stack.pop()
        cid = cur["id"]
        if cid in seen:
            continue
        seen.add(cid)
        if label_cache is not None:
            lbl = label_cache.get(cid)
            if lbl is None:
                lbl = _node_label_cleaned(cur)
                label_cache[cid] = lbl
        else:
            lbl = _node_label_cleaned(cur)
        if lbl and not _GENERIC_RES_ID_RE.fullmatch(lbl):
            out.append(lbl)
        stack.extend(reversed(children_by_id.get(cid, ())))
    return out


def _in_viewport(bounds: dict | None, viewport: tuple[int, int] | None) -> str:
    """Return 'visible', 'above', 'below', 'left', 'right', or 'none'."""
    if not bounds or bounds.get("width", 0) <= 0 or bounds.get("height", 0) <= 0:
        return "none"
    if not viewport or viewport[0] <= 0 or viewport[1] <= 0:
        return "visible"
    vw, vh = viewport
    x, y, w, h = bounds["x"], bounds["y"], bounds["width"], bounds["height"]
    if y + h <= 0:
        return "above"
    if y >= vh:
        return "below"
    if x + w <= 0:
        return "left"
    if x >= vw:
        return "right"
    return "visible"


def _preorder(kept_nodes: list[tuple], by_id: dict) -> list[tuple]:
    """Order kept nodes depth-first under their nearest kept ancestor, keeping sibling order."""
    kept_by_id = {entry[0]["id"]: entry for entry in kept_nodes}
    children: dict[str | None, list[str]] = {}
    anchor_cache: dict[str, str | None] = {}
    for entry in kept_nodes:
        node = entry[0]
        nid = node["id"]
        cur = node.get("parent_id")
        path: list[str] = []
        seen = {nid}
        anchor = None
        while cur and cur not in seen:
            if cur in kept_by_id:
                anchor = cur
                break
            if cur in anchor_cache:
                anchor = anchor_cache[cur]
                break
            seen.add(cur)
            path.append(cur)
            parent = by_id.get(cur)
            cur = parent.get("parent_id") if parent else None
        for pid in path:
            anchor_cache[pid] = anchor
        children.setdefault(anchor, []).append(nid)
    ordered: list[tuple] = []
    stack = list(reversed(children.get(None, [])))
    visited: set[str] = set()
    while stack:
        nid = stack.pop()
        if nid in visited:
            continue
        visited.add(nid)
        ordered.append(kept_by_id[nid])
        stack.extend(reversed(children.get(nid, [])))
    if len(ordered) != len(kept_nodes):
        ordered.extend(entry for entry in kept_nodes if entry[0]["id"] not in visited)
    return ordered


def _compute_depths(nodes: list[dict]) -> dict[str, int]:
    by_id = {n["id"]: n for n in nodes}
    depths: dict[str, int] = {}
    for n in nodes:
        nid = n["id"]
        if nid in depths:
            continue
        chain: list[str] = []
        seen: set[str] = set()
        cur = nid
        base = 0
        while cur and cur in by_id and cur not in seen:
            if cur in depths:
                base = depths[cur]
                break
            seen.add(cur)
            chain.append(cur)
            cur = by_id[cur].get("parent_id")
        else:
            base = 0
        # If loop terminated because cur was already in depths, each item in chain is 1 deeper than its parent.
        # If loop terminated at root or cycle, chain[-1] has depth 0 (when base == 0).
        if cur in depths:
            depth = base
            for item in reversed(chain):
                depth += 1
                depths[item] = depth
        else:
            depth = 0
            for item in reversed(chain):
                depths[item] = depth
                depth += 1
    return depths


def _structural_identity_key(
    node: dict,
    by_id: dict,
    parent_keys: dict[str, str],
    ordinal_map: dict[str, int],
    *,
    cleaned_lbl: str | None = None,
    cleaned_aid: str | None = None,
) -> str:
    """Build a stable semantic identity key for cross-snapshot diff matching."""
    win = node.get("window_id") or ""
    role = node.get("role") or "view"
    aid = clean_text(node.get("accessibility_id") or node.get("resource_id") or "") if cleaned_aid is None else cleaned_aid
    lbl = _node_label_cleaned(node) if cleaned_lbl is None else cleaned_lbl
    if aid and not _GENERIC_RES_ID_RE.fullmatch(aid):
        return f"aid:{win}:{role}:{aid}"
    pid = node.get("parent_id")
    p_anchor = parent_keys.get(pid, "root") if pid else "root"
    if lbl:
        return f"lbl:{win}:{role}:{truncate_graphemes(lbl, 64)}#{ordinal_map.get(node['id'], 0)}"
    return f"pos:{p_anchor}/{role}#{ordinal_map.get(node['id'], 0)}"


def build_compact_snapshot(
    snapshot: dict,
    *,
    mode: str = "compact",
    interactive_only: bool = False,
    visible_only: bool = True,
    max_depth: int | None = None,
    scope_selector: dict | None = None,
    window_id: str | None = None,
    properties_allowlist: list[str] | None = None,
    max_text_len: int = 140,
    ref_all: bool = False,
    generation: int | None = None,
    prior_ref_map: dict[str, str] | None = None,
    next_ref_counter: int = 1,
    viewport: tuple[int, int] | None = None,
    target: str = "",
    _label_cache: dict[str, str] | None = None,
    refs_only: bool = False,
) -> dict:
    """Produce a token-optimized compact/summary representation + internal ref table."""
    raw_nodes = snapshot.get("nodes") or []
    by_id, children_by_id = build_index(raw_nodes)

    # 1. Optional subtree scope & window filter
    scoped_ids: set[str] | None = None
    scope_matched: bool | None = None
    if scope_selector:
        matched = [n for n in raw_nodes if match_node(n, scope_selector, by_id, children_by_id)]
        scoped_ids = set()
        scope_matched = bool(matched)
        if matched:
            queue = deque(matched)
            while queue:
                cur = queue.popleft()
                if cur["id"] in scoped_ids:
                    continue
                scoped_ids.add(cur["id"])
                queue.extend(children_by_id.get(cur["id"], ()))

    nodes_pool = []
    for n in raw_nodes:
        if scoped_ids is not None and n["id"] not in scoped_ids:
            continue
        if window_id and n.get("window_id") != window_id and n.get("owner_app") != window_id:
            continue
        nodes_pool.append(n)

    depths = _compute_depths(nodes_pool) if max_depth is not None else {}
    base_depth = min(depths.values()) if depths else 0

    # 2. Compose / UIKit folding:
    # Fold unlabeled clickable containers (e.g. Compose Button wrapping a single TextView)
    # and skip redundant same-label child text/image nodes directly inside an interactive parent.
    label_cache: dict[str, str] = _label_cache if _label_cache is not None else {}

    def _cached_label(node: dict) -> str:
        cid = node["id"]
        cached = label_cache.get(cid)
        if cached is None:
            cached = _node_label_cleaned(node)
            label_cache[cid] = cached
        return cached

    interactive_cache: dict[str, bool] = {}

    def _cached_interactive(node: dict) -> bool:
        cid = node["id"]
        cached = interactive_cache.get(cid)
        if cached is None:
            cached = _is_interactive(node)
            interactive_cache[cid] = cached
        return cached

    folded_label: dict[str, str] = {}
    absorbed_ids: set[str] = set()
    desc_label_cache: dict[str, tuple[str, ...]] = {}
    for n in nodes_pool:
        nid = n["id"]
        if nid in absorbed_ids:
            continue
        role = n.get("role") or ""
        props = n.get("properties") or {}
        if role in INTERACTIVE_ROLES or props.get("clickable"):
            own_lbl = _cached_label(n)
            kids = children_by_id.get(nid, [])
            if not own_lbl and kids:
                # Promote child text labels onto the interactive parent & absorb non-interactive label children
                desc_labels = _collect_descendant_labels(nid, children_by_id, label_cache, desc_label_cache)
                if desc_labels:
                    promoted = " · ".join(dict.fromkeys(desc_labels))
                    folded_label[nid] = promoted
                    for k in kids:
                        if not _cached_interactive(k) and k.get("role") in ("text", "image", "view"):
                            absorbed_ids.add(k["id"])
            elif own_lbl and kids:
                # Absorb direct non-interactive child text/image with identical label
                for k in kids:
                    if not _cached_interactive(k) and k.get("role") in ("text", "image"):
                        if _cached_label(k) == own_lbl:
                            absorbed_ids.add(k["id"])

    # 3. Visibility & pruning + offscreen summary counts
    offscreen_counts = {"above": 0, "below": 0, "left": 0, "right": 0}
    kept_nodes = []
    kept_ids: set[str] = set()
    effective_interactive_only = interactive_only or (mode == "summary")

    for n in nodes_pool:
        nid = n["id"]
        if nid in absorbed_ids:
            continue
        if max_depth is not None and depths[nid] - base_depth > max_depth:
            continue
        role = n.get("role") or "view"
        props = n.get("properties") or {}
        lbl = folded_label.get(nid) or _cached_label(n)
        val = clean_text(str(n["value"])) if n.get("value") is not None else ""
        interactive = _cached_interactive(n)
        scrollable = role in SCROLL_ROLES or bool(props.get("scrollable"))

        vp_pos = _in_viewport(n.get("bounds") or n.get("raw_bounds"), viewport)
        is_vis = bool(n.get("visible", True)) and vp_pos == "visible"
        if visible_only and not is_vis:
            if interactive and vp_pos in offscreen_counts:
                offscreen_counts[vp_pos] += 1
            continue

        # Drop empty structural containers
        if role in STRUCTURAL_CONTAINER_ROLES and not interactive and not scrollable and not lbl and not val:
            continue
        if effective_interactive_only and not interactive and not scrollable:
            # In summary/interactive_only mode, keep short headings/alerts/dialog titles for context
            if role not in ("heading", "alert", "dialog", "sheet", "popover") or not lbl:
                continue

        # Deduplicate repeated label identical to kept nearest ancestor
        parent_lbl = ""
        if not interactive and lbl:
            cur_p = n.get("parent_id")
            seen_p = set()
            while cur_p and cur_p not in seen_p:
                seen_p.add(cur_p)
                if cur_p in kept_ids:
                    pnode = by_id.get(cur_p)
                    if pnode:
                        parent_lbl = folded_label.get(cur_p) or _cached_label(pnode)
                    break
                pnode = by_id.get(cur_p)
                cur_p = pnode.get("parent_id") if pnode else None

        if not interactive and lbl and parent_lbl and lbl == parent_lbl:
            continue

        kept_nodes.append((n, lbl, val, interactive, scrollable))
        kept_ids.add(nid)

    # The indented text reads as a tree only in pre-order. macOS AX and Windows UIA trees arrive breadth-first,
    # which printed children after all of their parent's siblings, under the wrong parent (macOS report D8).
    kept_nodes = _preorder(kept_nodes, by_id)

    # 4. Recompute compacted display depths (O(N) via memoization) and assign stable/dense @eN refs
    display_depths: dict[str, int] = {}
    if not refs_only and not effective_interactive_only:
        depth_memo: dict[str, int] = {}
        for n, _, _, _, _ in kept_nodes:
            nid = n["id"]
            cur = n.get("parent_id")
            seen = {nid}
            d = 0
            while cur and cur not in seen:
                if cur in depth_memo:
                    d += depth_memo[cur]
                    break
                seen.add(cur)
                if cur in kept_ids:
                    d += 1
                    if d >= 8:
                        break
                parent = by_id.get(cur)
                cur = parent.get("parent_id") if parent else None
            d = min(d, 8)
            display_depths[nid] = d
            depth_memo[nid] = d + 1

    # Compute structural keys for ref carry-forward
    ordinal_counters: dict[tuple, int] = {}
    ordinal_map: dict[str, int] = {}
    parent_keys: dict[str, str] = {}
    for n, lbl, _, _, _ in kept_nodes:
        pid = n.get("parent_id") or "root"
        key_tuple = (pid, n.get("role") or "view", lbl)
        idx = ordinal_counters.get(key_tuple, 0)
        ordinal_counters[key_tuple] = idx + 1
        ordinal_map[n["id"]] = idx

    ref_to_node_id: dict[str, str] = {}
    node_id_to_ref: dict[str, str] = {}
    identity_to_ref: dict[str, str] = {}
    used_refs: set[str] = set()
    ref_counter = next_ref_counter

    prior_ref_map = prior_ref_map or {}
    if refs_only:
        for n, _, _, interactive, scrollable in kept_nodes:
            nid = n["id"]
            props = n.get("properties") or {}
            skey = _structural_identity_key(n, by_id, parent_keys, ordinal_map, cleaned_lbl=label_cache.get(nid))
            parent_keys[nid] = skey
            if ref_all or interactive or scrollable or props.get("focused"):
                prior_ref = prior_ref_map.get(skey)
                if prior_ref and prior_ref not in used_refs:
                    ref = prior_ref
                else:
                    while f"@e{ref_counter}" in used_refs:
                        ref_counter += 1
                    ref = f"@e{ref_counter}"
                    ref_counter += 1
                used_refs.add(ref)
                ref_to_node_id[ref] = nid
                node_id_to_ref[nid] = ref
                identity_to_ref[skey] = ref
        return {
            "snapshot_id": snapshot.get("snapshot_id"),
            "generation": generation,
            "format": mode,
            "_ref_to_node_id": ref_to_node_id,
            "_node_id_to_ref": node_id_to_ref,
            "_identity_to_ref": identity_to_ref,
            "_next_ref_counter": ref_counter,
        }

    compact_items = []
    lines = []
    owner_apps = sorted({n.get("owner_app") for n in raw_nodes if n.get("owner_app")})
    vp_str = f"{viewport[0]}x{viewport[1]}" if viewport else ""
    gen_tag = f"s{generation}" if generation is not None else snapshot.get("snapshot_id", "")[:8]
    header_parts = [f"# {gen_tag}"]
    if target:
        header_parts.append(target)
    if vp_str:
        header_parts.append(vp_str)
    if owner_apps:
        header_parts.append(owner_apps[0])
    lines.append(" ".join(header_parts))

    if offscreen_counts["above"] > 0:
        lines.append(f"[offscreen above: {offscreen_counts['above']} interactive]")

    for n, lbl, val, interactive, scrollable in kept_nodes:
        nid = n["id"]
        role = n.get("role") or "view"
        props = n.get("properties") or {}
        skey = _structural_identity_key(n, by_id, parent_keys, ordinal_map, cleaned_lbl=label_cache.get(nid))
        parent_keys[nid] = skey

        ref = None
        if ref_all or interactive or scrollable or props.get("focused"):
            prior_ref = prior_ref_map.get(skey)
            if prior_ref and prior_ref not in used_refs:
                ref = prior_ref
            else:
                while f"@e{ref_counter}" in used_refs:
                    ref_counter += 1
                ref = f"@e{ref_counter}"
                ref_counter += 1
            used_refs.add(ref)
            ref_to_node_id[ref] = nid
            node_id_to_ref[nid] = ref
            identity_to_ref[skey] = ref

        short_lbl = truncate_graphemes(lbl, max_text_len)
        short_val = truncate_graphemes(val, max_text_len)

        # Compact non-default state flags only (omit enabled=true, visible=true, password=false)
        states = []
        if n.get("enabled") is False:
            states.append("disabled")
        if props.get("checked") is True:
            states.append("checked")
        elif props.get("checked") is False and props.get("checkable"):
            states.append("unchecked")
        if props.get("selected") is True:
            states.append("selected")
        if props.get("focused") is True:
            states.append("focused")
        if props.get("expanded") is True:
            states.append("expanded")
        elif props.get("expanded") is False:
            states.append("collapsed")
        if props.get("editable") is True and role != "textbox":
            states.append("editable")
        if props.get("password") is True:
            states.append("password")
        if n.get("occluded") is True:
            states.append("occluded")

        d = display_depths.get(nid, 0)
        indent = " " * d
        parts = []
        if ref:
            parts.append(ref)
        parts.append(role)
        if short_lbl:
            parts.append(f'"{short_lbl}"')
        if short_val and short_val != short_lbl and not (role in ("switch", "checkbox") and short_val in ("0", "1")):
            parts.append(f'val="{short_val}"')
        if states:
            parts.append("[" + ",".join(states) + "]")
        lines.append(indent + " ".join(parts))

        item = {
            "id": nid,
            "role": role,
        }
        if ref:
            item["ref"] = ref
            if generation is not None:
                item["pinned_ref"] = f"{ref}-s{generation}"
        if short_lbl:
            item["label"] = short_lbl
        if short_val and short_val != short_lbl:
            item["value"] = short_val
        if n.get("numeric_value") is not None:
            item["numeric_value"] = n["numeric_value"]
        if states:
            item["states"] = states
        if properties_allowlist:
            sel_props = {k: props[k] for k in properties_allowlist if k in props}
            if sel_props:
                item["properties"] = sel_props
        compact_items.append(item)

    if offscreen_counts["below"] > 0:
        lines.append(f"[offscreen below: {offscreen_counts['below']} interactive]")

    out = {
        "snapshot_id": snapshot.get("snapshot_id"),
        "generation": generation,
        "format": mode,
        "text": "\n".join(lines),
        "nodes": compact_items,
        "node_count": len(compact_items),
        "raw_node_count": len(raw_nodes),
        "truncated": bool(snapshot.get("truncated")),
        "offscreen": {k: v for k, v in offscreen_counts.items() if v > 0},
        "_ref_to_node_id": ref_to_node_id,
        "_node_id_to_ref": node_id_to_ref,
        "_identity_to_ref": identity_to_ref,
        "_next_ref_counter": ref_counter,
    }
    if snapshot.get("focused_element_id"):
        fid = snapshot["focused_element_id"]
        out["focused_ref"] = node_id_to_ref.get(fid)
        out["focused_element_id"] = fid
    if scope_matched is not None:
        out["scope_matched"] = scope_matched
    if snapshot.get("windows"):
        out["windows"] = [
            {"id": w.get("id"), "owner_app": w.get("owner_app"), "type": w.get("type"), "active": w.get("active")}
            for w in snapshot["windows"]
            if w.get("active") or w.get("modal") or w.get("type") in ("application", "dialog", "alert", "popover", "sheet", "system_ui")
        ]
    return out


def _semantic_node_signature(
    node: dict,
    *,
    cleaned_lbl: str | None = None,
    cleaned_aid: str | None = None,
) -> dict:
    """Extract normalized comparable semantic attributes for keyed diffing & reconstruction."""
    props = node.get("properties") or {}
    bounds = node.get("bounds")
    q_bounds = None
    if isinstance(bounds, dict):
        q_bounds = {
            "x": int(bounds.get("x", 0)),
            "y": int(bounds.get("y", 0)),
            "width": int(bounds.get("width", 0)),
            "height": int(bounds.get("height", 0)),
        }
    raw_val = node.get("value")
    return {
        "role": node.get("role") or "view",
        "label": _node_label_cleaned(node) if cleaned_lbl is None else cleaned_lbl,
        "text": clean_text(node.get("text")),
        "value": clean_text(str(raw_val)) if raw_val is not None else None,
        "numeric_value": node.get("numeric_value"),
        "enabled": node.get("enabled", True),
        "visible": node.get("visible", True),
        "occluded": bool(node.get("occluded", False)),
        "checked": props.get("checked"),
        "selected": props.get("selected"),
        "focused": props.get("focused"),
        "expanded": props.get("expanded"),
        "bounds": q_bounds,
        "parent_id": node.get("parent_id"),
        "window_id": node.get("window_id"),
        "accessibility_id": (
            clean_text(node.get("accessibility_id") or node.get("resource_id") or "")
            if cleaned_aid is None else cleaned_aid
        ),
    }


def _sig_cmp_tuple(sig: dict) -> tuple:
    b = sig["bounds"]
    bt = (b["x"], b["y"], b["width"], b["height"]) if b is not None else None
    return (
        sig["role"], sig["label"], sig["text"], sig["value"], sig["numeric_value"],
        sig["enabled"], sig["visible"], sig["occluded"],
        sig["checked"], sig["selected"], sig["focused"], sig["expanded"],
        sig["parent_id"], sig["window_id"], bt, sig["sibling_index"],
    )


def _bounds_changed(b1: dict | None, b2: dict | None, tolerance: int = 2) -> bool:
    if b1 is None and b2 is None:
        return False
    if b1 is None or b2 is None:
        return True
    return (
        abs(b1.get("x", 0) - b2.get("x", 0)) > tolerance
        or abs(b1.get("y", 0) - b2.get("y", 0)) > tolerance
        or abs(b1.get("width", 0) - b2.get("width", 0)) > tolerance
        or abs(b1.get("height", 0) - b2.get("height", 0)) > tolerance
    )


def _index_for_diff_with_cmp(
    snapshot: dict,
) -> tuple[OrderedDict[str, dict], dict[str, int], dict[str, tuple], dict[str, str]]:
    """Index nodes by unique structural key plus sibling order, C-comparable tuples, and cleaned labels."""
    nodes = snapshot.get("nodes") or []
    by_id: dict[str, dict] = {}
    sibling_order: dict[str, int] = {}
    sib_counts: dict[str, int] = {}
    ord_counts: dict[tuple, int] = {}
    ord_map: dict[str, int] = {}
    cleaned_labels: dict[str, str] = {}

    for n in nodes:
        nid = n["id"]
        by_id[nid] = n
        pid = n.get("parent_id") or "__root__"
        sib_idx = sib_counts.get(pid, 0)
        sib_counts[pid] = sib_idx + 1
        sibling_order[nid] = sib_idx

        role = n.get("role") or "view"
        lbl = _node_label_cleaned(n)
        cleaned_labels[nid] = lbl
        t = (pid, role, lbl)
        oidx = ord_counts.get(t, 0)
        ord_map[nid] = oidx
        ord_counts[t] = oidx + 1

    key_counts: dict[str, int] = {}
    parent_keys: dict[str, str] = {}
    indexed: OrderedDict[str, dict] = OrderedDict()
    cmp_map: dict[str, tuple] = {}

    for n in nodes:
        nid = n["id"]
        lbl = cleaned_labels[nid]
        aid = clean_text(n.get("accessibility_id") or n.get("resource_id") or "")
        base_key = _structural_identity_key(n, by_id, parent_keys, ord_map, cleaned_lbl=lbl, cleaned_aid=aid)
        seen = key_counts.get(base_key, 0)
        key_counts[base_key] = seen + 1
        unique_key = base_key if seen == 0 else f"{base_key}@{seen}"
        parent_keys[nid] = unique_key
        sig = _semantic_node_signature(n, cleaned_lbl=lbl, cleaned_aid=aid)
        sig["id"] = nid
        sig["sibling_index"] = sibling_order[nid]
        sig["key"] = unique_key
        indexed[unique_key] = sig
        cmp_map[unique_key] = _sig_cmp_tuple(sig)
    return indexed, sibling_order, cmp_map, cleaned_labels


_DIFF_INDEX_CACHE_LOCK = threading.Lock()
_DIFF_INDEX_CACHE: OrderedDict[int, tuple[dict, str | None, int, OrderedDict[str, dict], dict[str, tuple], dict[str, str]]] = OrderedDict()
_DIFF_INDEX_CACHE_MAX = 8


def _get_or_build_diff_index(
    snapshot: dict,
) -> tuple[OrderedDict[str, dict], dict[str, tuple], dict[str, str]]:
    """Return thread-safe cached (indexed, cmp_map, cleaned_labels) for *snapshot* without mutating any public dict."""
    key = id(snapshot)
    snap_id = snapshot.get("snapshot_id")
    node_count = len(snapshot.get("nodes") or ())
    with _DIFF_INDEX_CACHE_LOCK:
        cached = _DIFF_INDEX_CACHE.get(key)
        if cached is not None and cached[0] is snapshot and cached[1] == snap_id and cached[2] == node_count:
            _DIFF_INDEX_CACHE.move_to_end(key)
            return cached[3], cached[4], cached[5]
    idx, _, cmp_map, cleaned_labels = _index_for_diff_with_cmp(snapshot)
    with _DIFF_INDEX_CACHE_LOCK:
        _DIFF_INDEX_CACHE[key] = (snapshot, snap_id, node_count, idx, cmp_map, cleaned_labels)
        while len(_DIFF_INDEX_CACHE) > _DIFF_INDEX_CACHE_MAX:
            _DIFF_INDEX_CACHE.popitem(last=False)
    return idx, cmp_map, cleaned_labels


def _index_for_diff(snapshot: dict) -> tuple[OrderedDict[str, dict], dict[str, int]]:
    """Index nodes by unique structural key plus sibling order."""
    indexed, sibling_order, _, _ = _index_for_diff_with_cmp(snapshot)
    return indexed, sibling_order


def _snapshot_app_signature(snapshot: dict) -> tuple[str, tuple]:
    nodes = snapshot.get("nodes") or []
    wins = snapshot.get("windows") or []
    active_win = next((w for w in reversed(wins) if w.get("active")), wins[-1] if wins else None)
    owner = snapshot.get("foreground_app") or (active_win.get("owner_app") if active_win else "") or next(
        (n.get("owner_app") for n in nodes if n.get("owner_app")), ""
    )
    win_sig = tuple((w.get("owner_app"), w.get("type"), bool(w.get("active")), bool(w.get("modal"))) for w in wins)
    return owner, win_sig


def diff_snapshots(
    prev_entry: dict | None,
    curr_snapshot: dict,
    *,
    curr_generation: int,
    curr_viewport: tuple[int, int] | None = None,
    format_mode: str = "compact",
    bounds_tolerance: int = 2,
    full_recovery_ratio: float = 0.65,
    target: str = "",
    include_compact: bool = True,
) -> dict:
    """Compute a keyed structural diff between prev_entry and curr_snapshot with automatic full-snapshot recovery."""
    if prev_entry is None:
        compact = build_compact_snapshot(
            curr_snapshot, mode=format_mode if format_mode != "full" else "compact",
            generation=curr_generation, viewport=curr_viewport, target=target,
        )
        return {
            "mode": "full_recovery",
            "recovery_reason": "no_baseline",
            "from_generation": None,
            "to_generation": curr_generation,
            "snapshot_id": curr_snapshot["snapshot_id"],
            "snapshot": compact,
        }

    prev_snap = prev_entry["raw"]
    prev_gen = prev_entry["generation"]
    prev_vp = prev_entry.get("viewport")
    prev_owner, prev_wins = _snapshot_app_signature(prev_snap)
    curr_owner, curr_wins = _snapshot_app_signature(curr_snapshot)

    recovery_reason = None
    if prev_vp and curr_viewport and prev_vp != curr_viewport:
        recovery_reason = "viewport_changed"
    elif prev_owner and curr_owner and prev_owner != curr_owner:
        recovery_reason = "app_changed"

    prev_idx, prev_cmp, _ = _get_or_build_diff_index(prev_snap)
    curr_idx, curr_cmp, curr_labels = _get_or_build_diff_index(curr_snapshot)

    prev_keys = list(prev_idx.keys())
    curr_keys = list(curr_idx.keys())
    prev_set = prev_idx.keys()
    curr_set = curr_idx.keys()

    added_keys = [k for k in curr_keys if k not in prev_set]
    removed_keys = [k for k in prev_keys if k not in curr_set]
    common_keys = [k for k in curr_keys if k in prev_set]

    # Secondary positional pairing: pair removed+added nodes that represent the same
    # dynamic widget (e.g. Compose Text("Clicks: 0") -> Text("Clicks: 1") without resource_id)
    # sharing (window_id, parent_id, role) and same sibling_index or near-identical bounds.
    # Bucket added nodes by (window_id, parent_id, role) for O(M + K) pairing.
    paired_updates: list[tuple[str, str]] = []
    if added_keys and removed_keys:
        added_by_group: dict[tuple, list[str]] = {}
        for ak in added_keys:
            c = curr_idx[ak]
            added_by_group.setdefault((c["window_id"], c["parent_id"], c["role"]), []).append(ak)
        matched_added = set()
        matched_removed = set()
        pair_tol = max(8, bounds_tolerance)
        for rk in removed_keys:
            p = prev_idx[rk]
            candidates = added_by_group.get((p["window_id"], p["parent_id"], p["role"]))
            if not candidates:
                continue
            p_sib = p["sibling_index"]
            p_bounds = p["bounds"]
            for ak in candidates:
                if ak in matched_added:
                    continue
                c = curr_idx[ak]
                if p_sib == c["sibling_index"] or not _bounds_changed(p_bounds, c["bounds"], tolerance=pair_tol):
                    paired_updates.append((rk, ak))
                    matched_removed.add(rk)
                    matched_added.add(ak)
                    break
        if paired_updates:
            removed_keys = [k for k in removed_keys if k not in matched_removed]
            added_keys = [k for k in added_keys if k not in matched_added]

    denom = max(1, len(prev_keys), len(curr_keys))
    edit_ratio = (len(added_keys) + len(removed_keys)) / float(denom)
    if recovery_reason is None and edit_ratio > full_recovery_ratio and len(curr_keys) >= 6:
        recovery_reason = "edit_ratio_exceeded"

    if recovery_reason is not None:
        compact = build_compact_snapshot(
            curr_snapshot, mode=format_mode if format_mode != "full" else "compact",
            generation=curr_generation, viewport=curr_viewport, target=target,
            _label_cache=dict(curr_labels),
        )
        return {
            "mode": "full_recovery",
            "recovery_reason": recovery_reason,
            "edit_ratio": round(edit_ratio, 3),
            "from_generation": prev_gen,
            "to_generation": curr_generation,
            "snapshot_id": curr_snapshot["snapshot_id"],
            "window_changed": prev_wins != curr_wins,
            "snapshot": compact,
        }

    # Build compact snapshot carrying forward stable @eN refs from prev_entry!
    compact = build_compact_snapshot(
        curr_snapshot,
        mode=format_mode if format_mode != "full" else "compact",
        generation=curr_generation,
        prior_ref_map=prev_entry.get("identity_to_ref"),
        next_ref_counter=prev_entry.get("next_ref_counter", 1),
        viewport=curr_viewport,
        target=target,
        _label_cache=dict(curr_labels),
        refs_only=not include_compact,
    )
    curr_id_to_ref = compact["_node_id_to_ref"]
    prev_id_to_ref = prev_entry.get("node_id_to_ref") or {}

    added = []
    for k in added_keys:
        c = curr_idx[k]
        item = {
            "key": k,
            "id": c["id"],
            "role": c["role"],
        }
        if c.get("label"):
            item["label"] = c["label"]
        if c.get("text") and c.get("text") != c.get("label"):
            item["text"] = c["text"]
        if c.get("value") is not None:
            item["value"] = c["value"]
        if c.get("numeric_value") is not None:
            item["numeric_value"] = c["numeric_value"]
        if c.get("enabled") is False:
            item["enabled"] = False
        if c.get("visible") is False:
            item["visible"] = False
        if c.get("occluded"):
            item["occluded"] = True
        for flag in ("checked", "selected", "focused", "expanded"):
            if c.get(flag) is not None:
                item[flag] = c[flag]
        if c.get("bounds") is not None:
            item["bounds"] = c["bounds"]
        if c.get("parent_id") is not None:
            item["parent_id"] = c["parent_id"]
        if c.get("window_id"):
            item["window_id"] = c["window_id"]
        if c.get("accessibility_id"):
            item["accessibility_id"] = c["accessibility_id"]
        if c["id"] in curr_id_to_ref:
            item["ref"] = curr_id_to_ref[c["id"]]
        added.append(item)

    removed = []
    for k in removed_keys:
        p = prev_idx[k]
        item = {"key": k, "id": p["id"], "role": p.get("role", "unknown")}
        if p.get("label"):
            item["label"] = p["label"]
        if p["id"] in prev_id_to_ref:
            item["ref"] = prev_id_to_ref[p["id"]]
        removed.append(item)

    modified = []
    common_modified = 0
    reordered = []
    scalar_fields = (
        "role", "label", "text", "value", "numeric_value",
        "enabled", "visible", "occluded", "checked", "selected", "focused", "expanded",
        "parent_id", "window_id",
    )
    comparison_pairs = [(k, k) for k in common_keys] + paired_updates
    for pk, ck in comparison_pairs:
        if prev_cmp[pk] == curr_cmp[ck]:
            continue
        p = prev_idx[pk]
        c = curr_idx[ck]
        changes = {}
        for f in scalar_fields:
            pv = p[f]
            cv = c[f]
            if pv != cv:
                changes[f] = {"before": pv, "after": cv}
        if _bounds_changed(p["bounds"], c["bounds"], tolerance=bounds_tolerance):
            changes["bounds"] = {"before": p["bounds"], "after": c["bounds"]}
        if p["sibling_index"] != c["sibling_index"]:
            reordered.append({
                "key": ck, "id": c["id"], "role": c["role"], "label": c["label"],
                "ref": curr_id_to_ref.get(c["id"]),
                "before_index": p["sibling_index"], "after_index": c["sibling_index"],
            })
            changes["sibling_index"] = {"before": p["sibling_index"], "after": c["sibling_index"]}
        if changes:
            if pk == ck:
                common_modified += 1
            entry = {
                "key": ck, "id": c["id"], "role": c["role"], "label": c["label"],
                "changes": changes,
            }
            if pk != ck:
                entry["prev_key"] = pk
            if c["id"] in curr_id_to_ref:
                entry["ref"] = curr_id_to_ref[c["id"]]
            modified.append(entry)

    prev_focus = prev_snap.get("focused_element_id")
    curr_focus = curr_snapshot.get("focused_element_id")
    focus_changed = prev_focus != curr_focus
    window_changed = prev_wins != curr_wins

    # Compact human/LLM readable diff lines
    diff_lines = [f"# diff s{prev_gen} -> s{curr_generation} ({curr_snapshot['snapshot_id'][:8]})"]
    if window_changed:
        diff_lines.append("! window_changed")
    if focus_changed:
        diff_lines.append(f"! focus: {prev_id_to_ref.get(prev_focus, prev_focus)} -> {curr_id_to_ref.get(curr_focus, curr_focus)}")
    for r in removed:
        prefix = f"- {r['ref']} " if r.get("ref") else "- "
        diff_lines.append(f"{prefix}{r.get('role', 'unknown')} \"{truncate_graphemes(r.get('label', ''), 80)}\"")
    for a in added:
        prefix = f"+ {a['ref']} " if a.get("ref") else "+ "
        val_s = f" val=\"{truncate_graphemes(a.get('value', ''), 60)}\"" if a.get("value") else ""
        diff_lines.append(f"{prefix}{a.get('role', 'unknown')} \"{truncate_graphemes(a.get('label', ''), 80)}\"{val_s}")
    for m in modified:
        prefix = f"~ {m['ref']} " if m.get("ref") else "~ "
        ch_desc = ", ".join(
            f"{k}:{v['before']}->{v['after']}"
            for k, v in m["changes"].items()
            if k != "bounds"
        )
        if "bounds" in m["changes"]:
            ch_desc = (ch_desc + ", " if ch_desc else "") + "bounds_moved"
        diff_lines.append(f"{prefix}{m.get('role', 'unknown')} \"{truncate_graphemes(m.get('label', ''), 60)}\" ({ch_desc})")

    unchanged = not (added or removed or modified or focus_changed or window_changed)
    if unchanged:
        diff_lines.append("= unchanged")

    return {
        "mode": "diff",
        "unchanged": unchanged,
        "from_generation": prev_gen,
        "to_generation": curr_generation,
        "snapshot_id": curr_snapshot["snapshot_id"],
        "window_changed": window_changed,
        "focus_changed": focus_changed,
        "focused_element_id": curr_focus,
        "focused_ref": curr_id_to_ref.get(curr_focus) if curr_focus else None,
        "added": added,
        "removed": removed,
        "modified": modified,
        "reordered": reordered,
        "counts": {
            "added": len(added),
            "removed": len(removed),
            "modified": len(modified),
            "reordered": len(reordered),
            "unchanged": max(0, len(common_keys) - common_modified),
        },
        "text": "\n".join(diff_lines),
        "_compact_internal": compact,
    }


def apply_snapshot_diff(prev_snapshot: dict, diff: dict) -> dict:
    """Apply an incremental diff to prev_snapshot to reconstruct an equivalent semantic state."""
    if diff.get("mode") == "full_recovery":
        return copy.deepcopy(diff["snapshot"])
    state, _ = _index_for_diff(prev_snapshot)
    for rem in diff.get("removed", ()):
        state.pop(rem["key"], None)
    for mod in diff.get("modified", ()):
        src_key = mod.get("prev_key", mod["key"])
        dst_key = mod["key"]
        if src_key in state:
            item = state.pop(src_key)
            for field, delta in mod.get("changes", {}).items():
                item[field] = copy.deepcopy(delta["after"])
            if "id" in mod:
                item["id"] = mod["id"]
            item["key"] = dst_key
            state[dst_key] = item
    for add in diff.get("added", ()):
        state[add["key"]] = copy.deepcopy(add)
    return {
        "snapshot_id": diff.get("snapshot_id"),
        "generation": diff.get("to_generation"),
        "focused_element_id": diff.get("focused_element_id"),
        "nodes_by_key": state,
    }


class SnapshotHistory:
    """Bounded snapshot ring buffer + generation-pinned ref frame registry."""

    def __init__(self, max_entries: int = 8):
        self.max_entries = max(2, max_entries)
        self._lock = threading.RLock()
        self._gen = 100_000 + secrets.randbelow(800_000)
        self._entries: OrderedDict[int, dict] = OrderedDict()
        self.active_generation: int | None = None
        self.expired_ref_frame: bool = False

    def next_generation(self) -> int:
        with self._lock:
            self._gen += 1
            return self._gen

    def record(self, raw_snapshot: dict, compact: dict, *, viewport: tuple[int, int] | None = None) -> dict:
        with self._lock:
            gen = compact.get("generation") or self.next_generation()
            compact["generation"] = gen
            entry = {
                "generation": gen,
                "snapshot_id": raw_snapshot["snapshot_id"],
                "raw": raw_snapshot,
                "viewport": viewport,
                "ref_to_node_id": dict(compact.get("_ref_to_node_id") or {}),
                "node_id_to_ref": dict(compact.get("_node_id_to_ref") or {}),
                "identity_to_ref": dict(compact.get("_identity_to_ref") or {}),
                "next_ref_counter": compact.get("_next_ref_counter", 1),
            }
            self._entries[gen] = entry
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            self.active_generation = gen
            self.expired_ref_frame = False
            return entry

    def latest(self) -> dict | None:
        with self._lock:
            if not self._entries:
                return None
            return next(reversed(self._entries.values()))

    def get(self, generation: int | None = None, snapshot_id: str | None = None) -> dict | None:
        with self._lock:
            if generation is not None:
                return self._entries.get(generation)
            if snapshot_id is not None:
                for entry in reversed(self._entries.values()):
                    if entry["snapshot_id"] == snapshot_id:
                        return entry
                return None
            return self.latest()

    def expire_refs(self):
        """Synchronously expire active ref frame before mutating actions (ADR 0014)."""
        with self._lock:
            self.expired_ref_frame = True

    def resolve_ref(self, ref_str: str) -> tuple[dict, dict]:
        """Resolve `@eN` or `@eN-sG` to `(node_dict, entry)` or raise LookupError/ValueError."""
        body, pinned_gen = parse_ref(ref_str)
        with self._lock:
            if pinned_gen is not None:
                entry = self._entries.get(pinned_gen)
                if entry is None:
                    raise KeyError(f"expired_generation:{pinned_gen}")
            else:
                entry = self.latest()
                if entry is None:
                    raise KeyError("no_active_snapshot")
            nid = entry["ref_to_node_id"].get(body)
            if not nid:
                if pinned_gen is None:
                    # An unpinned ref that an older retained snapshot minted is stale, not missing (#94).
                    for older in reversed(self._entries.values()):
                        if older is not entry and body in older["ref_to_node_id"]:
                            raise KeyError(f"ref_from_older_snapshot:{body}:{older['generation']}")
                raise LookupError(f"ref_not_found:{body}")
            nodes_by_id = entry.get("_nodes_by_id")
            if nodes_by_id is None:
                nodes_by_id = {n["id"]: n for n in entry["raw"]["nodes"] if "id" in n}
                entry["_nodes_by_id"] = nodes_by_id
            node = nodes_by_id.get(nid)
            if node is None:
                raise LookupError(f"ref_node_missing:{body}")
            return node, entry
