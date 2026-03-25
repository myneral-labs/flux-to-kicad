#!/usr/bin/env python3
"""
flx_to_kicad.py - Convert Flux (Altium Flux / flux.ai) .flx files to KiCad format.

Produces:
  <output>.kicad_pcb  - PCB layout with placed footprints and net assignments
  <output>.net        - KiCad legacy netlist (importable into KiCad)
  <output>.kicad_sch  - KiCad 6 schematic with symbols, wires, and net labels

Usage:
  python3 flx_to_kicad.py <input.flx> [<output_stem>]

If output_stem is omitted, the input base name is used.
"""

import argparse
import base64
import json
import re
import sys
from pathlib import Path


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SCALE_SCH = 0.2      # flux schematic units → KiCad mm  (≈ 14.3 units per 2.54 mm pin pitch)
PIN_LEN_SCH = 2.54   # KiCad schematic pin stub length (mm)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_mm(value: str, fallback: float = 0.0) -> float:
    """Parse a value that may be expressed as '3.14mm' or '3.14'."""
    if not value:
        return fallback
    v = str(value).strip().lower().replace("mm", "").strip()
    try:
        return float(v)
    except ValueError:
        return fallback


def parse_position(pos_str: str):
    """Parse e.g. '-6.7329mm -13.3713mm ' -> (x_mm, y_mm)."""
    parts = pos_str.strip().split()
    x = parse_mm(parts[0]) if len(parts) > 0 else 0.0
    y = parse_mm(parts[1]) if len(parts) > 1 else 0.0
    return x, y


def sanitize_net_name(name: str) -> str:
    """Wrap net names containing special chars in double-quotes for KiCad."""
    special = set(" \t/\\()[]{}#=+*?")
    if any(c in name for c in special):
        return f'"{name}"'
    return name


# ---------------------------------------------------------------------------
# Simple S-expression parser/emitter helpers
# ---------------------------------------------------------------------------

def _replace_sexp_key_value(text: str, key: str, new_value: str) -> str:
    """
    Replace the first value token inside a top-level (key VALUE ...) form.
    Works for simple cases like (reference "REF**").
    """
    pattern = re.compile(
        r'(\(' + re.escape(key) + r'\s+)"[^"]*"', flags=re.IGNORECASE
    )
    result, n = pattern.subn(r'\g<1>' + f'"{new_value}"', text, count=1)
    if n:
        return result
    # Fallback: unquoted value
    pattern2 = re.compile(
        r'(\(' + re.escape(key) + r'\s+)\S+', flags=re.IGNORECASE
    )
    result, _ = pattern2.subn(r'\g<1>' + new_value, text, count=1)
    return result


def inject_net_into_pad(pad_text: str, net_num: int, net_name: str) -> str:
    """
    Add (net NUM "NAME") to the end of a pad S-expression (just before the last
    closing paren).
    If a net clause already exists, replace it.
    """
    safe_name = sanitize_net_name(net_name)
    net_clause = f'(net {net_num} {safe_name})'

    # Remove existing net clause
    existing = re.compile(r'\(net\s+\d+\s+[^\)]+\)')
    pad_text = existing.sub('', pad_text)

    # Insert before the last closing parenthesis
    last_close = pad_text.rfind(')')
    if last_close == -1:
        return pad_text + ' ' + net_clause
    return pad_text[:last_close] + ' ' + net_clause + pad_text[last_close:]


def update_footprint_reference(mod_text: str, reference: str) -> str:
    """Replace fp_text reference value."""
    # Pattern: (fp_text reference "OLD" ...)
    pattern = re.compile(
        r'(fp_text\s+reference\s+)"[^"]*"', flags=re.IGNORECASE
    )
    result, n = pattern.subn(r'\g<1>' + f'"{reference}"', mod_text, count=1)
    if n:
        return result
    pattern2 = re.compile(
        r'(fp_text\s+reference\s+)\S+', flags=re.IGNORECASE
    )
    result, _ = pattern2.subn(r'\g<1>' + reference, mod_text, count=1)
    return result


def set_footprint_position(mod_text: str, x: float, y: float, rot: float) -> str:
    """
    Inject (at X Y ROT) into the module header (immediately after the first
    (layer ...) clause).  Only removes a pre-existing top-level (at ...) that
    sits between (layer ...) and the first nested sub-element.
    """
    rot_str = f" {rot:.4f}" if rot != 0.0 else ""
    at_clause = f"(at {x:.4f} {y:.4f}{rot_str})"

    # Find the (layer ...) clause at the module header level
    layer_match = re.search(r'\(layer\s+[^\)]+\)', mod_text)
    if not layer_match:
        return mod_text + ' ' + at_clause

    after_layer = layer_match.end()

    # Look for an existing (at ...) immediately after (layer ...), before any
    # nested element (an element starts with a newline + optional spaces + '(')
    # Grab the text between layer end and the first nested element start
    tail = mod_text[after_layer:]
    at_pattern = re.compile(r'^\s*\(at\s+-?[\d.]+\s+-?[\d.]+(?:\s+-?[\d.]+)?\)')
    at_m = at_pattern.match(tail)
    if at_m:
        # Replace existing top-level at clause
        return (
            mod_text[:after_layer]
            + ' '
            + at_clause
            + tail[at_m.end():]
        )
    else:
        # Insert after layer clause
        return (
            mod_text[:after_layer]
            + ' '
            + at_clause
            + mod_text[after_layer:]
        )


def assign_pad_nets(mod_text: str, pad_net_map: dict) -> str:
    """
    For each pad NUMBER in pad_net_map {pad_number_str: (net_num, net_name)},
    locate the matching pad S-expression in mod_text and inject the net clause.
    Uses a simple state-machine to find pad(...) blocks.
    """
    result_parts = []
    i = 0
    n = len(mod_text)

    while i < n:
        # Find next (pad ...
        pad_start = mod_text.find('(pad ', i)
        if pad_start == -1:
            result_parts.append(mod_text[i:])
            break

        # Copy text before this pad
        result_parts.append(mod_text[i:pad_start])

        # Find end of this pad block (matching parentheses)
        depth = 0
        j = pad_start
        while j < n:
            if mod_text[j] == '(':
                depth += 1
            elif mod_text[j] == ')':
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1

        pad_block = mod_text[pad_start:j]

        # Determine pad number: (pad NUMBER type ...)
        pad_num_match = re.match(r'\(pad\s+"?(\w+)"?', pad_block)
        if pad_num_match:
            pad_num = pad_num_match.group(1)
            if pad_num in pad_net_map:
                net_num, net_name = pad_net_map[pad_num]
                pad_block = inject_net_into_pad(pad_block, net_num, net_name)

        result_parts.append(pad_block)
        i = j

    return ''.join(result_parts)


# ---------------------------------------------------------------------------
# Board-edge generator
# ---------------------------------------------------------------------------

def make_board_edge(x_min: float, y_min: float, x_max: float, y_max: float,
                    corner_radius: float = 0.0) -> str:
    """
    Generate GR_RECT or corner arcs for board edge cuts.
    Returns KiCad PCB S-expression lines.
    """
    lines = []
    if corner_radius > 0:
        r = corner_radius
        # Straight segments between rounded corners
        # Top
        lines.append(
            f'  (gr_line (start {x_min+r:.4f} {y_min:.4f}) (end {x_max-r:.4f} {y_min:.4f}) (layer "Edge.Cuts") (width 0.05))'
        )
        # Bottom
        lines.append(
            f'  (gr_line (start {x_max-r:.4f} {y_max:.4f}) (end {x_min+r:.4f} {y_max:.4f}) (layer "Edge.Cuts") (width 0.05))'
        )
        # Left
        lines.append(
            f'  (gr_line (start {x_min:.4f} {y_max-r:.4f}) (end {x_min:.4f} {y_min+r:.4f}) (layer "Edge.Cuts") (width 0.05))'
        )
        # Right
        lines.append(
            f'  (gr_line (start {x_max:.4f} {y_min+r:.4f}) (end {x_max:.4f} {y_max-r:.4f}) (layer "Edge.Cuts") (width 0.05))'
        )
        # Corners (arcs)
        # KiCad legacy arc: (gr_arc (start MID_X MID_Y) (end ARC_END_X ARC_END_Y) (angle 90) ...)
        lines.append(
            f'  (gr_arc (start {x_min+r:.4f} {y_min+r:.4f}) (end {x_min:.4f} {y_min+r:.4f}) (angle 90) (layer "Edge.Cuts") (width 0.05))'
        )
        lines.append(
            f'  (gr_arc (start {x_max-r:.4f} {y_min+r:.4f}) (end {x_max-r:.4f} {y_min:.4f}) (angle 90) (layer "Edge.Cuts") (width 0.05))'
        )
        lines.append(
            f'  (gr_arc (start {x_max-r:.4f} {y_max-r:.4f}) (end {x_max:.4f} {y_max-r:.4f}) (angle 90) (layer "Edge.Cuts") (width 0.05))'
        )
        lines.append(
            f'  (gr_arc (start {x_min+r:.4f} {y_max-r:.4f}) (end {x_min+r:.4f} {y_max:.4f}) (angle 90) (layer "Edge.Cuts") (width 0.05))'
        )
    else:
        lines.append(
            f'  (gr_rect (start {x_min:.4f} {y_min:.4f}) (end {x_max:.4f} {y_max:.4f}) (layer "Edge.Cuts") (width 0.05))'
        )
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Layer table for KiCad PCB
# ---------------------------------------------------------------------------

KICAD_LAYERS = """\
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (32 "B.Adhes" user)
    (33 "F.Adhes" user)
    (34 "B.Paste" user)
    (35 "F.Paste" user)
    (36 "B.SilkS" user)
    (37 "F.SilkS" user)
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (40 "Dwgs.User" user)
    (41 "Cmts.User" user)
    (42 "Eco1.User" user)
    (43 "Eco2.User" user)
    (44 "Edge.Cuts" user)
    (45 "Margin" user)
    (46 "B.CrtYd" user)
    (47 "F.CrtYd" user)
    (48 "B.Fab" user)
    (49 "F.Fab" user)
  )"""


# ---------------------------------------------------------------------------
# Main PCB builder
# ---------------------------------------------------------------------------

def build_kicad_pcb(flx: dict) -> str:
    pcb_nodes = flx.get('pcbLayoutNodes', {})
    schematic_nets = flx.get('nets', {})
    elements = flx.get('elements', {})

    # ------------------------------------------------------------------
    # 1. Map element UID -> label (reference designator)
    # ------------------------------------------------------------------
    uid_to_label: dict[str, str] = {}
    for uid, e in elements.items():
        uid_to_label[uid] = e.get('label', uid[:8])

    # ------------------------------------------------------------------
    # 2. Build NET table from schematic nets
    #    net_by_name: name -> net_number
    #    terminal_to_net: "elementUid__terminalUid" -> (net_number, net_name)
    # ------------------------------------------------------------------
    net_by_name: dict[str, int] = {'': 0}
    terminal_to_net: dict[str, tuple] = {}
    net_counter = 1

    for net_uid, net_obj in schematic_nets.items():
        name = net_obj.get('label', '') or net_obj.get('name', '')
        if not name:
            continue
        if name not in net_by_name:
            net_by_name[name] = net_counter
            net_counter += 1
        num = net_by_name[name]
        for pin_key in net_obj.get('pins', {}):
            terminal_to_net[pin_key] = (num, name)

    # Also map from pcb net nodes (they have a 'terminals' dict too)
    for node_uid, node in pcb_nodes.items():
        if node.get('type') != 'net':
            continue
        name = node.get('name', '')
        if not name:
            continue
        if name not in net_by_name:
            net_by_name[name] = net_counter
            net_counter += 1
        num = net_by_name[name]
        for term_key in node.get('terminals', {}):
            if isinstance(node['terminals'][term_key], bool):
                terminal_to_net[term_key] = (num, name)

    # ------------------------------------------------------------------
    # 3. Build pad-uid -> (net_num, net_name) lookup
    #    Pad uids are in format "elementUid__terminalUid"
    # ------------------------------------------------------------------
    pad_uid_to_net: dict[str, tuple] = {}
    for pad_uid, pad_node in pcb_nodes.items():
        if pad_node.get('type') != 'pad':
            continue
        # The pad uid IS the terminal key
        if pad_uid in terminal_to_net:
            pad_uid_to_net[pad_uid] = terminal_to_net[pad_uid]

    # ------------------------------------------------------------------
    # 4. Gather element-level info and their child footprints/pads
    # ------------------------------------------------------------------
    # element_uid -> { 'label', 'x', 'y', 'rot', 'layer',
    #                  'mod_text', 'pad_to_term_uid' }
    #   pad_to_term_uid: terminalId -> pad_uid
    components = {}

    for node_uid, node in pcb_nodes.items():
        if node.get('type') != 'element':
            continue

        rules = node.get('pcbNodeRuleSet', {})
        pos_str = rules.get('position', {}).get('value', '')
        rot_str = rules.get('rotation', {}).get('value', '0')
        layer_val = rules.get('layer', {}).get('value', 'F.Cu')
        flip = layer_val.strip().upper() not in ('F.CU', 'F.CU', '')

        x, y = parse_position(pos_str) if pos_str else (0.0, 0.0)
        rot = parse_mm(rot_str, 0.0)

        label = uid_to_label.get(node_uid, node.get('name', node_uid[:8]))

        components[node_uid] = {
            'label': label,
            'x': x,
            'y': y,
            'rot': rot,
            'layer': 'B.Cu' if flip else 'F.Cu',
            'mod_text': None,
            'footprint_name': '',
            'pad_to_term_uid': {},  # terminalId -> pad_uid
        }

    # ------------------------------------------------------------------
    # 5. Assign footprint text and pad mappings to components
    # ------------------------------------------------------------------
    for node_uid, node in pcb_nodes.items():
        if node.get('type') != 'footprint':
            continue
        parent_uid = node.get('parentUid', '')
        if parent_uid not in components:
            continue

        rules = node.get('pcbNodeRuleSet', {})
        b64 = rules.get('asset', {}).get('payloadAsBase64', '')
        if not b64:
            continue

        try:
            mod_text = base64.b64decode(b64).decode('utf-8', errors='replace')
        except Exception:
            continue

        components[parent_uid]['mod_text'] = mod_text
        components[parent_uid]['footprint_name'] = node.get('name', '')

    for node_uid, node in pcb_nodes.items():
        if node.get('type') != 'pad':
            continue
        # pad uid starts with element uid (first 36 chars = UUID)
        parent_elem_uid = node_uid[:36]
        if parent_elem_uid not in components:
            continue
        term_id = str(node.get('terminalId', ''))
        components[parent_elem_uid]['pad_to_term_uid'][term_id] = node_uid

    # ------------------------------------------------------------------
    # 6. Layout rules: board dimensions
    # ------------------------------------------------------------------
    board_margin = 2.0
    corner_radius = 0.0

    for node_uid, node in pcb_nodes.items():
        if node.get('type') == 'layout':
            rules = node.get('pcbNodeRuleSet', {})
            margin_str = rules.get('boardInsetMargin', {}).get('value', '')
            if margin_str:
                board_margin = parse_mm(margin_str, board_margin)
            cr_str = rules.get('cornerRadius', {}).get('value', '')
            if cr_str:
                corner_radius = parse_mm(cr_str, 0.0)

    # Compute bounding box from all component positions (rough estimate)
    xs = [c['x'] for c in components.values() if c.get('mod_text')]
    ys = [c['y'] for c in components.values() if c.get('mod_text')]

    if xs and ys:
        pad = 10.0 + board_margin
        x_min = min(xs) - pad
        y_min = min(ys) - pad
        x_max = max(xs) + pad
        y_max = max(ys) + pad
    else:
        x_min, y_min, x_max, y_max = -30.0, -40.0, 35.0, 40.0

    # ------------------------------------------------------------------
    # 7. Assemble the PCB file
    # ------------------------------------------------------------------
    lines = []
    lines.append('(kicad_pcb (version 4) (host kicad "flx_to_kicad")')
    lines.append('')
    lines.append('  (general')
    lines.append(f'    (links 0)')
    lines.append(f'    (no_connects 0)')
    lines.append(f'    (area {x_min:.4f} {y_min:.4f} {x_max:.4f} {y_max:.4f})')
    lines.append(f'    (thickness 1.6)')
    lines.append(f'    (drawings 0)')
    lines.append(f'    (tracks 0)')
    lines.append(f'    (zones 0)')
    lines.append(f'    (modules {len([c for c in components.values() if c["mod_text"]])})')
    lines.append(f'    (nets {len(net_by_name)})')
    lines.append('  )')
    lines.append('')
    lines.append('  (page A3)')
    lines.append('')
    lines.append(KICAD_LAYERS)
    lines.append('')

    # Net declarations
    lines.append(f'  (net 0 "")')
    for name, num in sorted(net_by_name.items(), key=lambda kv: kv[1]):
        if num == 0:
            continue
        lines.append(f'  (net {num} {sanitize_net_name(name)})')
    lines.append('')

    # Board edge cuts

    lines.append(make_board_edge(x_min, y_min, x_max, y_max, corner_radius))
    lines.append('')

    # Modules (footprints)
    for elem_uid, comp in components.items():
        mod_text = comp['mod_text']
        if not mod_text:
            # Emit a placeholder comment
            lines.append(f'  ; No footprint for {comp["label"]} ({elem_uid[:8]}...)')
            continue

        label = comp['label']
        x, y, rot = comp['x'], comp['y'], comp['rot']
        layer = comp['layer']

        # Build pad num -> net map for this component
        # pad_to_term_uid: terminalId -> pad_uid
        pad_net_map = {}  # terminalId -> (net_num, net_name)
        for term_id, pad_uid in comp['pad_to_term_uid'].items():
            if pad_uid in pad_uid_to_net:
                pad_net_map[term_id] = pad_uid_to_net[pad_uid]

        # Modify the kicad_mod:
        # 1. Change layer if placed on back
        if layer == 'B.Cu':
            mod_text = mod_text.replace('(layer F.Cu)', '(layer B.Cu)', 1)

        # 2. Update reference text
        mod_text = update_footprint_reference(mod_text, label)

        # 3. Inject position
        mod_text = set_footprint_position(mod_text, x, y, rot)

        # 4. Assign nets to pads
        if pad_net_map:
            mod_text = assign_pad_nets(mod_text, pad_net_map)

        # Indent and emit
        indented = '\n'.join('  ' + ln for ln in mod_text.splitlines())
        lines.append(indented)
        lines.append('')

    lines.append(')')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Netlist builder (KiCad legacy .net format)
# ---------------------------------------------------------------------------

def _is_virtual_element(label: str, cache: dict) -> bool:
    """Return True for portals, power flags, net wires, and tie elements."""
    # Portals have ' - ' separator (e.g. "U1 PA7 - J5 3")
    if ' - ' in label or '--' in label:
        return True
    if label.startswith('Net '):
        return True
    props = cache.get('properties', {})
    for v in props.values():
        if isinstance(v, dict):
            val = str(v.get('value', '')).lower()
            if val in ('portal', 'wire'):
                return True
    return False


def build_netlist(flx: dict) -> str:
    schematic_nets = flx.get('nets', {})
    elements = flx.get('elements', {})
    pcb_nodes = flx.get('pcbLayoutNodes', {})

    uid_to_label = {uid: e.get('label', uid[:8]) for uid, e in elements.items()}

    # Build terminalUid -> pin number from the PCB pad nodes
    # pad uid = "elementUid__terminalUid"; pad.terminalId = pad number
    terminal_to_pin: dict[str, str] = {}
    for pad_uid, node in pcb_nodes.items():
        if node.get('type') != 'pad':
            continue
        # Split the uid to get element and terminal portions
        parts = pad_uid.split('__', 1)
        if len(parts) == 2:
            term_id = str(node.get('terminalId', ''))
            if term_id:
                terminal_to_pin[parts[1]] = term_id

    # Gather component info from part cache; deduplicate by ref designator
    seen_refs: set[str] = set()
    components: dict[str, dict] = {}
    for uid, e in elements.items():
        label = e.get('label', '')
        cache = e.get('part_version_data_cache', {})
        if _is_virtual_element(label, cache):
            continue
        # Skip duplicate ref designators (e.g. multiple GND power symbols)
        if label in seen_refs:
            continue
        seen_refs.add(label)

        name = cache.get('name', label)

        # Collect default footprint name from kicad_mod assets
        footprint = ''
        for asset in cache.get('assets', {}).values():
            if asset.get('fileType') == 'kicad_mod':
                footprint = asset.get('name', '')
                break

        components[uid] = {
            'ref': label,
            'value': name,
            'footprint': footprint,
        }

    lines = []
    lines.append('(export (version D)')
    lines.append('  (design')
    lines.append(f'    (source "flx_to_kicad")')
    lines.append('  )')
    lines.append('  (components')
    for uid, comp in components.items():
        ref = comp['ref']
        val = comp['value']
        fp = comp['footprint']
        lines.append(f'    (comp (ref "{ref}")')
        lines.append(f'      (value "{val}")')
        if fp:
            lines.append(f'      (footprint "{fp}")')
        lines.append('    )')
    lines.append('  )')

    lines.append('  (nets')
    for net_uid, net_obj in schematic_nets.items():
        net_name = net_obj.get('label', '') or net_obj.get('name', '')
        if not net_name:
            continue
        pins = net_obj.get('pins', {})
        node_pins = []
        seen_ref_pin: set[tuple] = set()
        for pin_key, pin_info in pins.items():
            elem_uid = pin_info.get('elementUid', '')
            term_uid = pin_info.get('terminalUid', '')
            if not elem_uid:
                continue
            elem = elements.get(elem_uid, {})
            cache = elem.get('part_version_data_cache', {})
            ref = uid_to_label.get(elem_uid, elem_uid[:8])
            # Skip virtual/portal elements
            if _is_virtual_element(ref, cache):
                continue
            # Resolve pin number: first try pcb pad lookup
            pin_num = terminal_to_pin.get(term_uid, '')
            if not pin_num:
                # Fallback: extracted_element_cache
                ec = cache.get('extracted_element_cache', {})
                if term_uid in ec:
                    ec_props = ec[term_uid].get('properties', {})
                    pin_num_prop = ec_props.get('pin_number', {})
                    if isinstance(pin_num_prop, dict):
                        pin_num = str(pin_num_prop.get('value', ''))
                    else:
                        pin_num = str(pin_num_prop)
            if not pin_num:
                pin_num = term_uid[:8]
            dedup_key = (ref, pin_num)
            if dedup_key in seen_ref_pin:
                continue
            seen_ref_pin.add(dedup_key)
            node_pins.append((ref, pin_num))

        if node_pins:
            safe_name = net_name.replace('"', "'")
            lines.append(f'    (net (name "{safe_name}")')
            for ref, pin in node_pins:
                lines.append(f'      (node (ref "{ref}") (pin "{pin}"))')
            lines.append('    )')

    lines.append('  )')
    lines.append(')')
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Schematic builder
# ---------------------------------------------------------------------------

def build_kicad_schematic(flx: dict) -> str:
    """Build a KiCad 6 .kicad_sch schematic from .flx routeVertices data."""
    import uuid as _uuid

    elems = flx.get('elements', {})
    rverts = flx.get('routeVertices', {})
    nets_data = flx.get('nets', {})

    if not rverts:
        return ''

    uid_to_label = {uid: e.get('label', '') for uid, e in elems.items()}
    uid_to_cache = {uid: e.get('part_version_data_cache', {}) for uid, e in elems.items()}

    # ── coordinate transform ─────────────────────────────────────────────────
    # Flux: y increases upward (most values negative).  KiCad sch: y positive down.
    # kicad_x = (flux_x - x_off) * SCALE_SCH
    # kicad_y = -(flux_y - y_off) * SCALE_SCH  (flip + shift so y≥0)
    all_fx = [rv['position']['x'] for rv in rverts.values() if 'position' in rv]
    all_fy = [rv['position']['y'] for rv in rverts.values() if 'position' in rv]
    if not all_fx:
        return ''

    margin = 50.0
    x_off = min(all_fx) - margin
    y_off = max(all_fy) + margin  # max flux_y becomes kicad_y = 0 after flip

    def to_kicad(fx, fy):
        return round((fx - x_off) * SCALE_SCH, 4), round(-(fy - y_off) * SCALE_SCH, 4)

    # ── collect component pin positions from routeVertices ───────────────────
    comp_pins: dict = {}  # elem_uid → [(term_uid, fx, fy, vuid), ...]
    for vuid, rv in rverts.items():
        term = rv.get('terminal') or {}
        elem_uid = term.get('element_uid', '')
        term_uid = term.get('terminal_uid', '')
        if not elem_uid:
            continue
        pos = rv.get('position') or {}
        fx, fy = pos.get('x', 0.0), pos.get('y', 0.0)
        comp_pins.setdefault(elem_uid, []).append((term_uid, fx, fy, vuid))

    # ── filter to real (non-virtual) components ──────────────────────────────
    components: dict = {}
    for elem_uid, pins in comp_pins.items():
        label = uid_to_label.get(elem_uid, '')
        cache = uid_to_cache.get(elem_uid, {})
        if _is_virtual_element(label, cache):
            continue
        fxs = [p[1] for p in pins]
        fys = [p[2] for p in pins]
        cx, cy = sum(fxs) / len(fxs), sum(fys) / len(fys)
        kcx, kcy = to_kicad(cx, cy)
        components[elem_uid] = {
            'ref': label or elem_uid[:8],
            'kcx': kcx,
            'kcy': kcy,
            'cx': cx,
            'cy': cy,
            'pins': pins,
        }

    # ── pin stub angle from wire direction ───────────────────────────────────
    def pin_stub_angle(vuid, pkx, pky):
        """Return KiCad stub angle (0/90/180/270) based on outgoing wire direction."""
        rv = rverts.get(vuid) or {}
        conn = rv.get('connectedVertices') or {}
        if not conn:
            return 0
        conn_vuid = next(iter(conn))
        conn_rv = rverts.get(conn_vuid) or {}
        cp = conn_rv.get('position') or {}
        cx2, cy2 = to_kicad(cp.get('x', 0.0), cp.get('y', 0.0))
        wdx = cx2 - pkx
        wdy = cy2 - pky
        # stub goes OPPOSITE to wire direction; angle = direction stub extends FROM connection point
        if abs(wdx) >= abs(wdy):
            return 180 if wdx > 0 else 0
        else:
            return 270 if wdy > 0 else 90

    def stub_endpoint(rx, ry, ang):
        d = PIN_LEN_SCH
        if ang == 0:   return rx + d, ry
        if ang == 90:  return rx, ry + d
        if ang == 180: return rx - d, ry
        return rx, ry - d  # 270

    # ── lib_symbols ──────────────────────────────────────────────────────────
    # Only emit ONE lib_symbols entry per unique reference designator.
    lib_lines = ['  (lib_symbols']
    seen_lib_refs: set = set()
    for elem_uid, comp in components.items():
        ref = comp['ref']
        if ref in seen_lib_refs:
            continue
        seen_lib_refs.add(ref)
        sym_name = f'Flux:{ref}'
        sym_short = ref.replace(':', '_')
        kcx, kcy = comp['kcx'], comp['kcy']

        pin_data = []  # [(num_str, rel_x, rel_y, angle)]
        for i, (term_uid, fx, fy, vuid) in enumerate(comp['pins'], 1):
            pkx, pky = to_kicad(fx, fy)
            rx = round(pkx - kcx, 4)
            ry = round(pky - kcy, 4)
            ang = pin_stub_angle(vuid, pkx, pky)
            pin_data.append((str(i), rx, ry, ang))

        # Body: bounding box of stub endpoints with padding
        eps = [stub_endpoint(rx, ry, ang) for _, rx, ry, ang in pin_data]
        ep_xs = [e[0] for e in eps]
        ep_ys = [e[1] for e in eps]
        pad = 1.27
        bx0 = min(ep_xs) - pad
        bx1 = max(ep_xs) + pad
        by0 = min(ep_ys) - pad
        by1 = max(ep_ys) + pad
        if bx1 - bx0 < 2 * pad:
            bx0 -= pad; bx1 += pad
        if by1 - by0 < 2 * pad:
            by0 -= pad; by1 += pad

        lib_lines.append(f'    (symbol "{sym_name}"')
        lib_lines.append(f'      (in_bom yes) (on_board yes)')
        lib_lines.append(f'      (symbol "{sym_short}_0_1"')
        lib_lines.append(
            f'        (rectangle (start {bx0:.3f} {by0:.3f}) (end {bx1:.3f} {by1:.3f})'
        )
        lib_lines.append(
            f'          (stroke (width 0) (type default)) (fill (type background)))'
        )
        lib_lines.append('      )')
        lib_lines.append(f'      (symbol "{sym_short}_1_1"')
        for pin_num, rx, ry, ang in pin_data:
            lib_lines.append(
                f'        (pin unspecified line (at {rx:.4f} {ry:.4f} {ang})'
                f' (length {PIN_LEN_SCH:.3f})'
            )
            lib_lines.append(
                f'          (name "~" (effects (font (size 1.27 1.27))))'
            )
            lib_lines.append(
                f'          (number "{pin_num}" (effects (font (size 1.27 1.27)))))'
            )
        lib_lines.append('      )')
        lib_lines.append('    )')
    lib_lines.append('  )')

    # ── wires ────────────────────────────────────────────────────────────────
    wire_lines = []
    seen_pairs: set = set()
    for vuid, rv in rverts.items():
        pos = rv.get('position') or {}
        x1, y1 = to_kicad(pos.get('x', 0.0), pos.get('y', 0.0))
        for conn_vuid in (rv.get('connectedVertices') or {}):
            pair = tuple(sorted([vuid, conn_vuid]))
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            cpos = (rverts.get(conn_vuid) or {}).get('position') or {}
            x2, y2 = to_kicad(cpos.get('x', 0.0), cpos.get('y', 0.0))
            wu = str(_uuid.uuid4())
            wire_lines.append(f'  (wire (pts (xy {x1} {y1}) (xy {x2} {y2}))')
            wire_lines.append(f'    (stroke (width 0) (type default)) (uuid "{wu}")')
            wire_lines.append('  )')

    # ── junctions (vertices with 3+ connections) ─────────────────────────────
    junc_lines = []
    for vuid, rv in rverts.items():
        if len(rv.get('connectedVertices') or {}) >= 3:
            pos = rv.get('position') or {}
            jx, jy = to_kicad(pos.get('x', 0.0), pos.get('y', 0.0))
            junc_lines.append(
                f'  (junction (at {jx} {jy}) (diameter 0) (color 0 0 0 0)'
                f' (uuid "{_uuid.uuid4()}"))'
            )

    # ── net labels (one per net, at a real component's terminal vertex) ───────
    term_to_pos: dict = {}
    for vuid, rv in rverts.items():
        term = rv.get('terminal') or {}
        tu = term.get('terminal_uid', '')
        if tu:
            pos = rv.get('position') or {}
            term_to_pos[tu] = (pos.get('x', 0.0), pos.get('y', 0.0))

    label_lines = []
    placed_label_pts: set = set()
    for net_uid, net_obj in nets_data.items():
        net_name = net_obj.get('label', '') or net_obj.get('name', '')
        if not net_name:
            continue
        for pin_info in (net_obj.get('pins') or {}).values():
            eu = pin_info.get('elementUid', '')
            tu = pin_info.get('terminalUid', '')
            if not eu or not tu:
                continue
            if _is_virtual_element(uid_to_label.get(eu, ''), uid_to_cache.get(eu, {})):
                continue
            if tu not in term_to_pos:
                continue
            fx, fy = term_to_pos[tu]
            lx, ly = to_kicad(fx, fy)
            pos_key = (round(lx, 2), round(ly, 2))
            if pos_key in placed_label_pts:
                continue
            placed_label_pts.add(pos_key)
            safe_name = net_name.replace('"', "'")
            label_lines.append(f'  (label "{safe_name}" (at {lx} {ly} 0)')
            label_lines.append(
                f'    (effects (font (size 1.27 1.27)) (justify left bottom))'
            )
            label_lines.append(f'    (uuid "{_uuid.uuid4()}"))')
            break

    # ── symbol instances ─────────────────────────────────────────────────────
    sym_lines = []
    for elem_uid, comp in components.items():
        ref = comp['ref']
        kcx, kcy = comp['kcx'], comp['kcy']
        cache = uid_to_cache.get(elem_uid, {})
        props = cache.get('properties', {})
        value = ''
        for key in ('value', 'part_number', 'mpn'):
            v = props.get(key)
            if v is None:
                continue
            val = str(v.get('value', '') if isinstance(v, dict) else v)
            if val and val.lower() != 'null':
                value = val
                break
        if not value:
            value = ref
        value = value.replace('"', "'")

        su = str(_uuid.uuid4())
        sym_lines.append(
            f'  (symbol (lib_id "Flux:{ref}") (at {kcx} {kcy} 0) (unit 1)'
        )
        sym_lines.append(f'    (in_bom yes) (on_board yes) (uuid "{su}")')
        sym_lines.append(
            f'    (property "Reference" "{ref}" (id 0) (at {kcx} {round(kcy - 3.81, 4)} 0)'
        )
        sym_lines.append(
            f'      (effects (font (size 1.27 1.27))))'
        )
        sym_lines.append(
            f'    (property "Value" "{value}" (id 1) (at {kcx} {round(kcy + 2.54, 4)} 0)'
        )
        sym_lines.append(
            f'      (effects (font (size 1.27 1.27))))'
        )
        for i in range(1, len(comp['pins']) + 1):
            sym_lines.append(f'    (pin "{i}" (uuid "{_uuid.uuid4()}"))')
        sym_lines.append('  )')

    # ── assemble ─────────────────────────────────────────────────────────────
    doc = []
    doc.append('(kicad_sch (version 20211123) (generator flx_to_kicad)')
    doc.append('')
    doc.extend(lib_lines)
    doc.append('')
    doc.extend(wire_lines)
    if junc_lines:
        doc.append('')
        doc.extend(junc_lines)
    if label_lines:
        doc.append('')
        doc.extend(label_lines)
    doc.append('')
    doc.extend(sym_lines)
    doc.append('')
    doc.append('  (sheet_instances')
    doc.append('    (path "/" (page "1")))')
    doc.append(')')
    return '\n'.join(doc)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description='Convert Flux .flx files to KiCad PCB and netlist.'
    )
    parser.add_argument('input', help='Input .flx file')
    parser.add_argument(
        'output', nargs='?', default=None,
        help='Output stem (default: same as input without extension)'
    )
    args = parser.parse_args()

    input_path = Path(args.input)
    if not input_path.exists():
        print(f'Error: file not found: {input_path}', file=sys.stderr)
        sys.exit(1)

    output_stem = args.output if args.output else input_path.stem
    output_base = Path(output_stem)

    print(f'Reading {input_path} ...')
    with open(input_path, 'r', encoding='utf-8') as f:
        flx = json.load(f)

    # --- PCB ---
    print('Building KiCad PCB ...')
    pcb_text = build_kicad_pcb(flx)
    pcb_path = output_base.with_suffix('.kicad_pcb')
    pcb_path.write_text(pcb_text, encoding='utf-8')
    print(f'  Wrote {pcb_path}')

    # --- Netlist ---
    print('Building KiCad netlist ...')
    net_text = build_netlist(flx)
    net_path = output_base.with_suffix('.net')
    net_path.write_text(net_text, encoding='utf-8')
    print(f'  Wrote {net_path}')

    # --- Schematic ---
    print('Building KiCad schematic ...')
    sch_text = build_kicad_schematic(flx)
    if sch_text:
        sch_path = output_base.with_suffix('.kicad_sch')
        sch_path.write_text(sch_text, encoding='utf-8')
        print(f'  Wrote {sch_path}')
    else:
        print('  No schematic data found, skipping.')

    # Summary
    pcb_nodes = flx.get('pcbLayoutNodes', {})
    n_elements = sum(1 for n in pcb_nodes.values() if n.get('type') == 'element')
    n_footprints = sum(
        1 for n in pcb_nodes.values()
        if n.get('type') == 'footprint' and
        n.get('pcbNodeRuleSet', {}).get('asset', {}).get('payloadAsBase64')
    )
    nets = flx.get('nets', {})
    print()
    print(f'Summary:')
    print(f'  PCB elements : {n_elements}')
    print(f'  Footprints   : {n_footprints}')
    print(f'  Nets         : {len(nets)}')
    print('Done.')


if __name__ == '__main__':
    main()
