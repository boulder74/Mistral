#!/usr/bin/env python3
"""Resolve a zenon symbol reference (TYPE=130) into native elements (TYPE=129).

Rules implemented (derived from Buffer_1_Compact -> Buffer_1_Compact_Resolved):
1. A TYPE=130 element links to a symbol in the project library via LinkName.
2. Resolving replaces the reference with the linked symbol's content:
   - exactly one child  -> the child is inlined (offset by the reference position)
   - multiple children  -> a TYPE=129 group named after the reference is created
3. TYPE=129 groups are kept; their children are resolved recursively.
4. Substitutions (SubstituteSource -> SubstituteDestination, '*' wildcards)
   are applied at every reference level and composed across levels.
   Each text node is substituted exactly once with its composed substitution set.
5. Assembly groups (HMI_Assembly_*) define a default substitution derived from
   their name: Dummy -> <variant>__<type>, where <type> is the word after
   HMI_Assembly_ and <variant> everything after it (Subst:RelProps).
   A reference's own substitution takes priority over inherited ones.
6. GEOMETRY: zenon scales the linked symbol's content to the reference frame.
   scale = reference.Width/Height / symbol.OriginalWidth/OriginalHeight.
   This scaling is composed across all nesting levels and applied to
   StartX/StartY/Width/Height/OriginalWidth/OriginalHeight, rectangle corners
   and polygon/polyline Coordinates, so the resolved element has exactly the
   same geometry as the original symbol instance.
7. Every TYPE=129 group gets OriginalWidth/OriginalHeight = Width/Height, so
   zenon renders child elements at face value (no additional scaling).
8. ExpProps_N entries override properties at paths like
   Group/#/Element/#/Element.Property (separator '/#/'). Paths are applied
   during resolution so they also reach inside expanded references.
   Property values are expressed in the library content space and are scaled
   together with the target element.
9. Result element is renamed '<Name>_Resolved', TYPE=129, reference frame kept.
10. Sibling names are deduplicated with _1, _2, ... suffixes; Elements_N tags
    are renumbered sequentially per parent.
"""
import copy
import os
import re
import sys
import xml.etree.ElementTree as ET

LIBRARY = '/tmp/agent-files/session-uploads-87176bb1/01a29d47-1bac-72e3-9a2a-7d0df02a1383/ProjectLibrary2.XML'
SCREEN = '/tmp/agent-files/session-uploads-87176bb1/01a29d4b-56ca-7089-a96b-0519ae2bdfd9/Stirrer_2__Compact2.XML'
OUTPUT = '/workspace/Stirrer_2__Compact_Resolved.XML'
REFERENCE_NAME = 'HMI_Device_Compact'
MAX_DEPTH = 25

GEOM_X = ['StartX', 'Width', 'OriginalWidth', 'CornerAll_X', 'CornerLeftTop_X',
          'CornerRightTop_X', 'CornerRightBottom_X', 'CornerLeftBottom_X']
GEOM_Y = ['StartY', 'Height', 'OriginalHeight', 'CornerAll_Y', 'CornerLeftTop_Y',
          'CornerRightTop_Y', 'CornerRightBottom_Y', 'CornerLeftBottom_Y']


def fmt(x):
    if abs(x - round(x)) < 1e-9:
        return str(int(round(x)))
    return f'{x:.4f}'.rstrip('0').rstrip('.')


def num(elem, tag, default=0.0):
    e = elem.find(tag)
    if e is None or not e.text:
        return default
    try:
        return float(e.text)
    except ValueError:
        return default


def content_size(symbol):
    """Coordinate space of a symbol's children: OriginalWidth/Height."""
    w = num(symbol, 'OriginalWidth', num(symbol, 'Width'))
    h = num(symbol, 'OriginalHeight', num(symbol, 'Height'))
    return w, h


def scale_geometry(elem, sx, sy):
    """Scale an element's own geometry (not its children) by (sx, sy)."""
    for tag in GEOM_X:
        e = elem.find(tag)
        if e is not None and e.text:
            v = float(e.text)
            if v != -1:
                e.text = fmt(v * sx)
    for tag in GEOM_Y:
        e = elem.find(tag)
        if e is not None and e.text:
            v = float(e.text)
            if v != -1:
                e.text = fmt(v * sy)
    c = elem.find('Coordinates')
    if c is not None and c.text:
        trailing = c.text.endswith(';')
        parts = []
        for pair in c.text.split(';'):
            if not pair:
                continue
            x, y = pair.split('/')
            parts.append(f'{fmt(float(x) * sx)}/{fmt(float(y) * sy)}')
        c.text = ';'.join(parts) + (';' if trailing else '')


def load_symbols(path):
    root = ET.parse(path).getroot()
    apartment = root.find('Apartment')
    symbols = {}
    for s in apartment.findall('Symbol'):
        name = s.find('Name')
        if name is not None and name.text:
            symbols[name.text] = s
    return symbols


def own_children(elem):
    return [c for c in elem if c.tag.startswith('Elements_')]


def elem_name(elem):
    n = elem.find('Name')
    return n.text if n is not None else None


def make_substituter(source, destination, match_case=False):
    literals = [p for p in source.split('*') if p]
    if not literals:
        return lambda text: text
    flags = 0 if match_case else re.IGNORECASE

    def substitute(text):
        if not text:
            return text
        result = text
        for lit in literals:
            result = re.sub(re.escape(lit), destination, result, flags=flags)
        return result

    return substitute


def element_substitutions(elem, inherited):
    # The element's own substitution comes first so that it wins over
    # inherited ones with the same source literal (innermost wins).
    subs = []
    src = elem.find('SubstituteSource')
    dst = elem.find('SubstituteDestination')
    if src is not None and dst is not None and src.text and dst.text is not None:
        mc = elem.find('SubstituteMatchCase')
        on = elem.find('SubstituteOnName')
        match_case = mc is not None and mc.text == 'TRUE'
        on_name = on is not None and on.text == 'TRUE'
        subs.append((make_substituter(src.text, dst.text, match_case), on_name))
    subs.extend(inherited)
    return subs


def apply_substitutions(elem, subs):
    for node in elem.iter():
        if node.tag in ('Name', 'VisualName'):
            for func, on_name in subs:
                if on_name and node.text:
                    node.text = func(node.text)
        elif node.tag != 'LinkName':
            for func, _ in subs:
                if node.text:
                    node.text = func(node.text)


def dedup_name(parent, node):
    name_elem = node.find('Name')
    if name_elem is None or not name_elem.text:
        return
    base = name_elem.text
    existing = set()
    for sib in own_children(parent):
        if sib is node:
            continue
        n = sib.find('Name')
        if n is not None and n.text:
            existing.add(n.text)
    if base not in existing:
        return
    i = 1
    while f'{base}_{i}' in existing:
        i += 1
    name_elem.text = f'{base}_{i}'
    vis = node.find('VisualName')
    if vis is not None and vis.text == base:
        vis.text = name_elem.text


def strip_reference_fields(elem):
    for tag in ['LinkName', 'SubstituteSource', 'SubstituteDestination',
                'SubstituteOnName', 'SubstituteMatchCase', 'SubstituteCombinedName',
                'SubstituteInterlockings', 'MultipleSubstitution',
                'SubstituteOnlyOnceInstantiated']:
        for e in elem.findall(tag):
            elem.remove(e)
    for e in list(elem):
        if e.tag.startswith('ExpProps_'):
            elem.remove(e)


def apply_property(node, prop, value_xml, warnings):
    try:
        value_node = ET.fromstring(value_xml)
    except ET.ParseError:
        warnings.append(f'ExpProp value not XML: {value_xml}')
        return
    value_node.tag = prop
    existing = node.find(prop)
    if existing is not None:
        node.remove(existing)
    node.append(value_node)


def find_target(root, name):
    """Find an Elements_* node (including root itself) by Name."""
    for c in root.iter():
        if c.tag.startswith('Elements_'):
            n = c.find('Name')
            if n is not None and n.text == name:
                return c
    return None


def has_own_wrapper_values(elem):
    """True if the element carries own variable wrapper children
    (ExternalVisualName) holding a non-empty value, e.g. a concrete
    visibility variable set on a reference."""
    for c in elem:
        if not c.get('ExternalVisualName'):
            continue
        if c.text and c.text.strip():
            return True
        for tag in ('ProjectVar', 'SymVarName', 'Name', 'ProjectFunction'):
            v = c.find(tag)
            if v is not None and v.text and v.text.strip():
                return True
    return False


def resize_to_parent_borders(child, parent):
    """Resize a child element to the parent group's right and bottom borders,
    keeping its left/top position."""
    w = num(parent, 'Width') - num(child, 'StartX')
    h = num(parent, 'Height') - num(child, 'StartY')
    for tag, value in (('Width', w), ('Height', h)):
        e = child.find(tag)
        if e is not None:
            e.text = fmt(value)


def collect_own_expprops(elem):
    """Collect the reference's own ExpProps entries that carry a value."""
    result = []
    for e in elem:
        if e.tag.startswith('ExpProps'):
            n = e.find('Name')
            v = e.find('ExpPropValue')
            if n is not None and n.text and v is not None and v.text:
                result.append((n.text, v.text))
    return result


GEOM_POS_X = {'StartX'}
GEOM_POS_Y = {'StartY'}
GEOM_SCALE_X = {'Width', 'OriginalWidth', 'CornerAll_X', 'CornerLeftTop_X',
                'CornerRightTop_X', 'CornerRightBottom_X', 'CornerLeftBottom_X'}
GEOM_SCALE_Y = {'Height', 'OriginalHeight', 'CornerAll_Y', 'CornerLeftTop_Y',
                'CornerRightTop_Y', 'CornerRightBottom_Y', 'CornerLeftBottom_Y'}


def transform_geometry(node, geom):
    """Transform a geometry ExpProp value from the linked symbol's content
    space into output space: position values get scale + offset, size and
    corner values get scale only (mirroring scale_geometry)."""
    sx, sy, dx, dy = geom
    tag = node.tag
    if tag == 'Coordinates':
        if node.text:
            trailing = node.text.endswith(';')
            parts = []
            for pair in node.text.split(';'):
                if not pair:
                    continue
                x, y = pair.split('/')
                parts.append(f'{fmt(float(x) * sx)}/{fmt(float(y) * sy)}')
            node.text = ';'.join(parts) + (';' if trailing else '')
        return node
    if not node.text:
        return node
    try:
        v = float(node.text)
    except ValueError:
        return node
    if tag in GEOM_POS_X:
        node.text = fmt(v * sx + dx)
    elif tag in GEOM_POS_Y:
        node.text = fmt(v * sy + dy)
    elif tag in GEOM_SCALE_X:
        node.text = fmt(v * sx)
    elif tag in GEOM_SCALE_Y:
        node.text = fmt(v * sy)
    return node


def has_own_visibility_var(elem):
    """True if the element carries own visibility settings: a VisVariable
    wrapper with a non-empty variable name."""
    for c in elem:
        if c.get('ExternalVisualName') == 'VisibilityVariable':
            for tag in ('SymVarName', 'ProjectVar'):
                v = c.find(tag)
                if v is not None and v.text and v.text.strip():
                    return True
    return False


def apply_own_visibility(ref, node, subs):
    """Apply the reference's own visibility settings (variable wrapper and
    from/to limits) to a resolved content root element."""
    vis = None
    for c in ref:
        if c.get('ExternalVisualName') == 'VisibilityVariable':
            vis = c
            break
    if vis is None:
        return
    vis = copy.deepcopy(vis)
    apply_substitutions(vis, subs)
    idx = None
    for j, c in enumerate(list(node)):
        if c.get('ExternalVisualName') == 'VisibilityVariable':
            if idx is None:
                idx = j
            node.remove(c)
    node.insert(idx if idx is not None else len(node), vis)
    for tag in ('VisibilityType', 'VisibilityFromLimit', 'VisibilityFrom', 'VisibilityTo'):
        src_el = ref.find(tag)
        dst = node.find(tag)
        if src_el is not None:
            if dst is None:
                dst = ET.SubElement(node, tag)
            dst.text = src_el.text


def apply_own_expprops(targets, own_expprops, subs, warnings, geom=None):
    """Apply a reference's own ExpProps (Element.Property or path /#/) to the
    resolved content. Values are substituted with the composed substitutions."""
    for name, value_xml in own_expprops:
        try:
            value_node = ET.fromstring(value_xml)
        except ET.ParseError:
            warnings.append(f'ExpProp value not XML: {value_xml[:80]}')
            continue
        apply_substitutions(value_node, subs)
        if '/#/' in name:
            parts = name.split('/#/')
            current = None
            for t in targets:
                current = find_target(t, parts[0])
                if current is not None:
                    break
            if current is not None:
                for part in parts[1:-1]:
                    current = find_target(current, part)
                    if current is None:
                        break
            last = parts[-1]
        else:
            elem_part, prop = name.rsplit('.', 1)
            current = None
            for t in targets:
                current = find_target(t, elem_part)
                if current is not None:
                    break
            last = prop
            parts = None
        if current is None:
            warnings.append(f'ExpProp target not found: {name}')
            continue
        prop = last
        if '/#/' in name and '.' in last:
            elem_part, prop = last.rsplit('.', 1)
            if elem_part:
                nxt = find_target(current, elem_part)
                if nxt is not None:
                    current = nxt
                else:
                    warnings.append(f'ExpProp target not found: {name}')
                    continue
        # Variable definition format (Ver/MainVersion attributes): update the
        # variable wrapper identified by ExternalVisualName, or a direct
        # element with the same tag (e.g. DynMinVar/DynMaxVar).
        if value_node.get('Ver') is not None:
            wrapper = None
            for c in current:
                if c.get('ExternalVisualName') == value_node.tag:
                    wrapper = c
                    break
            if wrapper is None:
                wrapper = current.find(value_node.tag)
            if wrapper is None:
                warnings.append(f'Variable wrapper not found for {name} ({value_node.tag})')
                continue
            name_child = value_node.find('SymVarName')
            if name_child is None:
                name_child = value_node.find('Name')
            main_name = name_child.text if name_child is not None and name_child.text else value_node.text
            if wrapper.get('ExternalVisualName') is None:
                # Direct element storage: variable name as text content
                wrapper.text = main_name
                continue
            # zenon fills the project child (ProjectVar/ProjectFunction) with
            # the resolved name as well; other children are copied as-is and
            # empty value children never clear existing wrapper content.
            for src in value_node:
                dst = wrapper.find(src.tag)
                if dst is None:
                    dst = ET.SubElement(wrapper, src.tag)
                if src.tag in ('ProjectVar', 'ProjectFunction'):
                    dst.text = src.text if src.text else main_name
                elif src.text:
                    dst.text = src.text
            continue
        # Simple property: replace or append the property element
        if geom is not None:
            value_node = transform_geometry(value_node, geom)
        for c in list(current):
            if c.tag == prop or c.tag == value_node.tag:
                current.remove(c)
        current.append(value_node)


def resolve_symbol_children(symbol_name, subs, symbols, depth, warnings, expprops, scale):
    if depth > MAX_DEPTH:
        warnings.append(f'Max depth reached at {symbol_name}')
        return []
    symbol = symbols.get(symbol_name)
    if symbol is None:
        warnings.append(f'Symbol not found in library: {symbol_name}')
        return []
    exp = [(list(parts), None, value) for parts, value in expprops]
    result = []
    matched = set()
    for child in own_children(symbol):
        cname = elem_name(child)
        child_exp = []
        for i, (parts, prop, value) in enumerate(exp):
            if not parts:
                continue
            first = parts[0]
            if '.' in first:
                ename, p = first.rsplit('.', 1)
                if ename == cname:
                    child_exp.append((parts[1:], p, value))
                    matched.add(i)
            elif first == cname:
                child_exp.append((parts[1:], None, value))
                matched.add(i)
        for rc in resolve_element(child, subs, symbols, depth + 1, warnings, child_exp, scale):
            result.append(rc)
    for i, (parts, prop, value) in enumerate(exp):
        if parts and i not in matched:
            warnings.append(f"ExpProp path not matched at {symbol_name}: {'/#/'.join(parts)}")
    return result


def resolve_element(elem, subs, symbols, depth, warnings, expprops, scale):
    sx, sy = scale
    etype = elem.get('TYPE')
    link = elem.find('LinkName')
    cname = elem_name(elem)

    prop_exp = [(parts, prop, value) for parts, prop, value in expprops if prop is not None]
    nav_exp = [(parts, value) for parts, prop, value in expprops if prop is None and parts]

    if etype == '130' and link is not None and link.text:
        own_subs = element_substitutions(elem, subs)
        own_expprops = collect_own_expprops(elem)
        # Working copy of the reference with its own property overrides applied
        # (ExpProp values are expressed in the library content space).
        ref = copy.deepcopy(elem)
        for parts, prop, value in prop_exp:
            apply_property(ref, prop, value, warnings)
        linked_symbol = symbols.get(link.text)
        if linked_symbol is None:
            warnings.append(f'Symbol not found in library: {link.text}')
            scale_geometry(ref, sx, sy)
            apply_substitutions(ref, subs)
            return [ref]
        cw, ch = content_size(linked_symbol)
        rw, rh = num(ref, 'Width'), num(ref, 'Height')
        ref_sx = rw / cw if cw > 0 else 1.0
        ref_sy = rh / ch if ch > 0 else 1.0
        child_scale = (sx * ref_sx, sy * ref_sy)
        linked = resolve_symbol_children(link.text, own_subs, symbols, depth, warnings, nav_exp, child_scale)
        if not linked:
            scale_geometry(ref, sx, sy)
            apply_substitutions(ref, subs)
            return [ref]
        if len(linked) == 1 and not has_own_wrapper_values(ref):
            node = linked[0]
            # Inline: shift the child by the reference position (in output space)
            x = node.find('StartX')
            y = node.find('StartY')
            if x is not None:
                x.text = fmt(num(node, 'StartX') + num(ref, 'StartX') * sx)
            if y is not None:
                y.text = fmt(num(node, 'StartY') + num(ref, 'StartY') * sy)
            apply_own_expprops([node], own_expprops, own_subs, warnings, geom=(child_scale[0], child_scale[1], num(ref, 'StartX') * sx, num(ref, 'StartY') * sy))
            return [node]
        group = copy.deepcopy(ref)
        strip_reference_fields(group)
        group.set('TYPE', '129')
        scale_geometry(group, sx, sy)
        apply_substitutions(group, own_subs)
        for c in linked:
            group.append(c)
        if has_own_visibility_var(ref):
            for c in linked:
                apply_own_visibility(ref, c, own_subs)
        apply_own_expprops([group], own_expprops, own_subs, warnings, geom=(child_scale[0], child_scale[1], 0.0, 0.0))
        return [group]

    if etype == '129' and link is not None and link.text:
        own_subs = element_substitutions(elem, subs)
        own_expprops = collect_own_expprops(elem)
        node = copy.deepcopy(elem)
        for parts, prop, value in prop_exp:
            apply_property(node, prop, value, warnings)
        strip_reference_fields(node)
        linked_symbol = symbols.get(link.text)
        linked = []
        if linked_symbol is not None:
            cw, ch = content_size(linked_symbol)
            rw, rh = num(node, 'Width'), num(node, 'Height')
            ref_sx = rw / cw if cw > 0 else 1.0
            ref_sy = rh / ch if ch > 0 else 1.0
            linked = resolve_symbol_children(link.text, own_subs, symbols, depth, warnings,
                                             nav_exp, (sx * ref_sx, sy * ref_sy))
        else:
            warnings.append(f'Symbol not found in library: {link.text}')
        scale_geometry(node, sx, sy)
        apply_substitutions(node, own_subs)
        for c in own_children(node):
            node.remove(c)
        for c in linked:
            node.append(c)
        apply_own_expprops([node], own_expprops, own_subs, warnings, geom=(sx * ref_sx, sy * ref_sy, 0.0, 0.0))
        return [node]

    # Native element or plain group
    node = copy.deepcopy(elem)
    for parts, prop, value in prop_exp:
        apply_property(node, prop, value, warnings)
    for c in own_children(node):
        node.remove(c)
    # Assembly groups (HMI_Assembly_*) define a default substitution derived
    # from their name: Dummy -> <variant>__<type>, where <type> is the word
    # after HMI_Assembly_ and <variant> everything after it (Subst:RelProps).
    # This matches the substitutions the library defines on the group's own
    # references (e.g. Fill_Media1 -> Fill_Media1__ServiceControl). A trailing
    # variant letter (e.g. Lock04a) is stripped, so linked variables do not
    # carry the letter index and may be shared between variants.
    node_subs = subs
    name = elem_name(elem)
    if name and name.startswith('HMI_Assembly_'):
        parts = name.split('_')
        if len(parts) >= 4:
            variant = re.sub(r'(?<=\d)[a-z]$', '', '_'.join(parts[3:]))
            destination = f'{variant}__{parts[2]}'
        elif len(parts) == 3:
            destination = f'{parts[2]}__{parts[1]}'
        else:
            destination = None
        if destination:
            node_subs = subs + [(make_substituter('*Dummy*', destination), True)]
    scale_geometry(node, sx, sy)
    apply_substitutions(node, node_subs)
    fill_project_vars(node)
    is_data_assembly = bool(name and name.startswith('HMI_Assembly_DataAssembly_'))
    for c in own_children(elem):
        ccname = elem_name(c)
        child_exp = []
        for parts, prop, value in expprops:
            if not parts:
                continue
            first = parts[0]
            if '.' in first:
                ename, p = first.rsplit('.', 1)
                if ename == ccname:
                    child_exp.append((parts[1:], p, value))
            elif first == ccname:
                child_exp.append((parts[1:], None, value))
        for rc in resolve_element(c, node_subs, symbols, depth + 1, warnings, child_exp, scale):
            if is_data_assembly and ccname and ccname.startswith('HMI_Icon'):
                resize_to_parent_borders(rc, node)
            node.append(rc)
    for parts, value in nav_exp:
        first = parts[0]
        ename = first.rsplit('.', 1)[0] if '.' in first else first
        if not any(elem_name(c) == ename for c in own_children(elem)):
            warnings.append(f"ExpProp path not matched at {cname}: {'/#/'.join(parts)}")
    return [node]


def renumber(elem):
    idx = 0
    for c in list(elem):
        if c.tag.startswith('Elements_'):
            c.tag = f'Elements_{idx}'
            idx += 1
            renumber(c)


def dedupe_tree(parent):
    for c in own_children(parent):
        dedup_name(parent, c)
        dedupe_tree(c)


def fill_project_vars(elem):
    """zenon fills the project child of named wrappers copied from library
    symbols: ProjectVar = SymVarName for variable wrappers, ProjectFunction =
    Name for function wrappers."""
    for wrapper in elem.iter():
        evn = wrapper.get('ExternalVisualName')
        if not evn:
            continue
        if evn.endswith('Variable') or evn.endswith('Var'):
            sv = wrapper.find('SymVarName')
            if sv is None or not sv.text or not sv.text.strip():
                continue
            pv = wrapper.find('ProjectVar')
            if pv is None:
                pv = ET.Element('ProjectVar')
                wrapper.insert(0, pv)
            if not pv.text or not pv.text.strip():
                pv.text = sv.text
        elif evn == 'Function':
            name = wrapper.find('Name')
            if name is None or not name.text or not name.text.strip():
                continue
            pf = wrapper.find('ProjectFunction')
            if pf is None:
                pf = ET.Element('ProjectFunction')
                wrapper.insert(0, pf)
            if not pf.text or not pf.text.strip():
                pf.text = name.text


def rename_letter_suffixes(elem):
    """Replace trailing variant letter suffixes in element Name/VisualName
    (digit followed by a lowercase letter, e.g. Lock04a) with sequential
    numeric suffixes per base name: the variants of each base are sorted by
    their letter and numbered _1, _2, ... (e.g. Lock01c -> Lock01_1,
    Lock01d -> Lock01_2)."""
    pattern = re.compile(r'^(.*\d)([a-z])$')
    variants = {}
    for e in elem.iter():
        if not e.tag.startswith('Elements_'):
            continue
        for tag in ('Name', 'VisualName'):
            n = e.find(tag)
            if n is None or not n.text:
                continue
            m = pattern.match(n.text)
            if m:
                variants.setdefault(m.group(1), set()).add((m.group(2), n.text))
    mapping = {}
    for base, items in variants.items():
        for i, (letter, full) in enumerate(sorted(items), start=1):
            mapping[full] = f'{base}_{i}'
    for e in elem.iter():
        if not e.tag.startswith('Elements_'):
            continue
        for tag in ('Name', 'VisualName'):
            n = e.find(tag)
            if n is not None and n.text in mapping:
                n.text = mapping[n.text]


def enforce_original_size(elem):
    """For every TYPE=129 group set OriginalWidth/Height = Width/Height so
    zenon renders children at face value in the coordinate space we wrote."""
    for e in elem.iter():
        if e.tag.startswith('Elements_') and e.get('TYPE') == '129':
            w = e.find('Width')
            h = e.find('Height')
            ow = e.find('OriginalWidth')
            oh = e.find('OriginalHeight')
            if w is not None:
                if ow is None:
                    ow = ET.SubElement(e, 'OriginalWidth')
                ow.text = w.text
            if h is not None:
                if oh is None:
                    oh = ET.SubElement(e, 'OriginalHeight')
                oh.text = h.text


def serialize(root):
    xml = ET.tostring(root, encoding='unicode')
    xml = re.sub(r' />', '/>', xml)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + xml


def strip_native_expprops(elem):
    """Native zenon elements (buttons, numerical values, dynamic texts,
    groups) must not carry ExpProps nodes; only symbol references
    (TYPE=130) may have exported symbol properties."""
    for e in elem.iter():
        if not e.tag.startswith('Elements_') or e.get('TYPE') == '130':
            continue
        for c in list(e):
            if c.tag.startswith('ExpProps'):
                e.remove(c)


def main():
    symbols = load_symbols(LIBRARY)
    print(f'Loaded {len(symbols)} symbols from library')

    screen_tree = ET.parse(SCREEN)
    screen_root = screen_tree.getroot()
    picture = screen_root.find('Apartment').find('Picture')

    reference = None
    for c in own_children(picture):
        if elem_name(c) == REFERENCE_NAME:
            reference = c
            break
    if reference is None:
        print(f'Reference {REFERENCE_NAME} not found in screen')
        sys.exit(1)

    link = reference.find('LinkName').text
    print(f'Resolving {REFERENCE_NAME} -> {link}')
    subs = element_substitutions(reference, [])
    # zenon replaces the [PEAName] placeholder with the instance's substitution
    # destination without the trailing underscore (e.g. Buffer_1_ -> Buffer_1).
    dst_elem = reference.find('SubstituteDestination')
    if dst_elem is not None and dst_elem.text:
        pea_name = dst_elem.text.rstrip('_')
        subs.append((lambda text, _pea=pea_name: text.replace('[PEAName]', _pea) if text else text, False))
    expprops = []
    for c in reference:
        if c.tag.startswith('ExpProps_'):
            n = c.find('Name')
            v = c.find('ExpPropValue')
            if n is not None and n.text and v is not None:
                expprops.append((n.text.split('/#/'), v.text or ''))
    print(f'Substitutions: {len(subs)}, ExpProps: {len(expprops)}')

    root_symbol = symbols.get(link)
    if root_symbol is None:
        print(f'Root symbol {link} not found in library')
        sys.exit(1)
    cw, ch = content_size(root_symbol)
    top_scale = (num(reference, 'Width') / cw if cw > 0 else 1.0,
                 num(reference, 'Height') / ch if ch > 0 else 1.0)
    print(f'Top-level scale: {top_scale[0]:.4f} x {top_scale[1]:.4f}')

    warnings = []
    children = resolve_symbol_children(link, subs, symbols, 0, warnings, expprops, top_scale)
    print(f'Resolved {len(children)} top-level children')

    resolved = copy.deepcopy(reference)
    strip_reference_fields(resolved)
    resolved.set('TYPE', '129')
    original_name = elem_name(resolved)
    resolved.find('Name').text = original_name + '_Resolved'
    vis = resolved.find('VisualName')
    if vis is not None:
        vis.text = original_name + '_Resolved'
    for c in own_children(resolved):
        resolved.remove(c)
    for c in children:
        resolved.append(c)

    # Match zenon's resolved-element structure
    rw = resolved.find('Width')
    rh = resolved.find('Height')
    if rw is not None:
        resolved.append(ET.Element('OriginalWidth'))
        resolved.find('OriginalWidth').text = rw.text
    if rh is not None:
        resolved.append(ET.Element('OriginalHeight'))
        resolved.find('OriginalHeight').text = rh.text

    enforce_original_size(resolved)
    rename_letter_suffixes(resolved)
    dedupe_tree(resolved)
    renumber(resolved)
    fill_project_vars(resolved)

    picture.append(resolved)
    renumber(picture)

    for w in warnings[:30]:
        print(f'WARNING: {w}')
    if len(warnings) > 30:
        print(f'... and {len(warnings) - 30} more warnings')
    print(f'Total warnings: {len(warnings)}')

    strip_native_expprops(screen_root)

    with open(OUTPUT, 'w', encoding='utf-8') as f:
        f.write(serialize(screen_root))

    size = os.path.getsize(OUTPUT)
    print(f'Output written to {OUTPUT} ({size} bytes)')

    remaining = resolved.findall('.//*[@TYPE="130"]')
    print(f'Remaining TYPE=130 elements inside resolved: {len(remaining)}')
    types = {}
    for e in resolved.iter():
        if e.tag.startswith('Elements_'):
            t = e.get('TYPE') or 'None'
            types[t] = types.get(t, 0) + 1
    print('Element types in resolved:', dict(sorted(types.items(), key=lambda x: int(x[0]) if x[0].isdigit() else -1)))

    vars_found = set()
    for tag in ('ProjectVar', 'SymVarName'):
        for e in resolved.iter(tag):
            if e.text:
                vars_found.add(e.text)
    print(f'Unique variables: {len(vars_found)}')
    dummy_left = [v for v in vars_found if 'Dummy' in v]
    print(f'Leftover Dummy variables: {len(dummy_left)}')

    tooltips = [e.text for e in resolved.iter('Tooltip') if e.text and '@Stirrer@' in e.text]
    print(f'Tooltips containing @Stirrer@: {len(tooltips)}')


if __name__ == '__main__':
    main()
