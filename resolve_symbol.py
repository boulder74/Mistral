#!/usr/bin/env python3
"""Resolve a zenon symbol reference (TYPE=130) into native elements (TYPE=129).

Rules implemented (derived from Buffer_1_Compact -> Buffer_1_Compact_Resolved):
1. A TYPE=130 element links to a symbol in the project library via LinkName.
2. Resolving replaces the reference with the linked symbol's content:
   - exactly one child  -> the child is inlined
   - multiple children  -> a TYPE=129 group named after the reference is created
3. TYPE=129 groups are kept; their children are resolved recursively.
4. Substitutions (SubstituteSource -> SubstituteDestination, '*' wildcards)
   are applied at every reference level and composed across levels.
   Each text node is substituted exactly once with its composed substitution set.
5. ExpProps_N entries override properties at paths like
   Group/#/Element/#/Element.Property (separator '/#/'). Paths are applied
   during resolution so they also reach inside expanded references.
6. Result element is renamed '<Name>_Resolved', TYPE=129, reference position kept.
7. Sibling names are deduplicated with _1, _2, ... suffixes; Elements_N tags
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
    """Build a substitution function from a zenon substitute pattern.

    'Buffer_*' -> 'Buffer_1_' replaces literal 'Buffer_' with 'Buffer_1_'.
    '*Dummy*' -> 'PIT01__AnaMon' replaces literal 'Dummy'.
    """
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
    """Compose substitutions of a reference element with inherited ones."""
    subs = list(inherited)
    src = elem.find('SubstituteSource')
    dst = elem.find('SubstituteDestination')
    if src is not None and dst is not None and src.text and dst.text is not None:
        mc = elem.find('SubstituteMatchCase')
        on = elem.find('SubstituteOnName')
        match_case = mc is not None and mc.text == 'TRUE'
        on_name = on is not None and on.text == 'TRUE'
        subs.append((make_substituter(src.text, dst.text, match_case), on_name))
    return subs


def apply_substitutions(elem, subs):
    """Apply substitution functions to all text nodes of an element tree."""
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
    """Ensure unique Name among siblings, appending _1, _2, ..."""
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
                'SubstituteOnlyOnceInstantiated', 'PropSymbolNumber']:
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


def resolve_symbol_children(symbol_name, subs, symbols, depth, warnings, expprops):
    """Resolve direct children of a library symbol.

    expprops: list of (parts, value_xml) navigation entries whose first part
    should match child names.
    """
    if depth > MAX_DEPTH:
        warnings.append(f'Max depth reached at {symbol_name}')
        return []
    symbol = symbols.get(symbol_name)
    if symbol is None:
        warnings.append(f'Symbol not found in library: {symbol_name}')
        return []
    # Convert to (parts, prop=None, value) form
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
        for rc in resolve_element(child, subs, symbols, depth + 1, warnings, child_exp):
            result.append(rc)
    for i, (parts, prop, value) in enumerate(exp):
        if parts and i not in matched:
            warnings.append(f"ExpProp path not matched at {symbol_name}: {'/#/'.join(parts)}")
    return result


def resolve_element(elem, subs, symbols, depth, warnings, expprops):
    """Resolve one element; returns list of nodes replacing it.

    expprops: list of (parts, prop, value).
    """
    etype = elem.get('TYPE')
    link = elem.find('LinkName')
    cname = elem_name(elem)

    prop_exp = [(parts, prop, value) for parts, prop, value in expprops if prop is not None]
    nav_exp = [(parts, value) for parts, prop, value in expprops if prop is None and parts]

    if etype == '130' and link is not None and link.text:
        own_subs = element_substitutions(elem, subs)
        linked = resolve_symbol_children(link.text, own_subs, symbols, depth, warnings, nav_exp)
        if not linked:
            node = copy.deepcopy(elem)
            apply_substitutions(node, subs)
            targets = [node]
        elif len(linked) == 1:
            targets = linked
        else:
            group = copy.deepcopy(elem)
            strip_reference_fields(group)
            group.set('TYPE', '129')
            apply_substitutions(group, own_subs)
            for c in linked:
                group.append(c)
            targets = [group]
        for t in targets:
            for parts, prop, value in prop_exp:
                apply_property(t, prop, value, warnings)
        return targets

    if etype == '129' and link is not None and link.text:
        own_subs = element_substitutions(elem, subs)
        linked = resolve_symbol_children(link.text, own_subs, symbols, depth, warnings, nav_exp)
        node = copy.deepcopy(elem)
        strip_reference_fields(node)
        apply_substitutions(node, own_subs)
        for c in own_children(node):
            node.remove(c)
        for c in linked:
            node.append(c)
        for parts, prop, value in prop_exp:
            apply_property(node, prop, value, warnings)
        return [node]

    # Native element or plain group
    # Assembly groups (HMI_Assembly_*) define a default substitution derived
    # from their name: Dummy -> <last>__<second-to-last> (Subst:RelProps).
    node_subs = subs
    name = elem_name(elem)
    if name and name.startswith('HMI_Assembly_'):
        parts = name.split('_')
        if len(parts) >= 2:
            destination = f'{parts[-1]}__{parts[-2]}'
            node_subs = subs + [(make_substituter('*Dummy*', destination), True)]
    node = copy.deepcopy(elem)
    for c in own_children(node):
        node.remove(c)
    apply_substitutions(node, node_subs)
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
        for rc in resolve_element(c, node_subs, symbols, depth + 1, warnings, child_exp):
            node.append(rc)
    for parts, prop, value in prop_exp:
        apply_property(node, prop, value, warnings)
    # Remaining navigation expprops that match no child: warn
    for parts, value in nav_exp:
        first = parts[0]
        ename = first.rsplit('.', 1)[0] if '.' in first else first
        if not any(elem_name(c) == ename for c in own_children(elem)):
            warnings.append(f"ExpProp path not matched at {cname}: {'/#/'.join(parts)}")
    return [node]


def apply_expprops_to_resolved_root(resolved, expprops, warnings):
    """Apply any top-level ExpProps whose path has a single part."""
    for exp in expprops:
        name_elem = exp.find('Name')
        value_elem = exp.find('ExpPropValue')
        if name_elem is None or value_elem is None or not name_elem.text:
            continue
        parts = name_elem.text.split('/#/')
        if len(parts) == 1 and '.' in parts[0]:
            ename, prop = parts[0].rsplit('.', 1)
            apply_property(resolved, prop, value_elem.text or '', warnings)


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


def serialize(root):
    xml = ET.tostring(root, encoding='unicode')
    xml = re.sub(r' />', '/>', xml)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + xml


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
    expprops = []
    for c in reference:
        if c.tag.startswith('ExpProps_'):
            n = c.find('Name')
            v = c.find('ExpPropValue')
            if n is not None and n.text and v is not None:
                expprops.append((n.text.split('/#/'), v.text or ''))
    print(f'Substitutions: {len(subs)}, ExpProps: {len(expprops)}')

    warnings = []
    children = resolve_symbol_children(link, subs, symbols, 0, warnings, expprops)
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

    dedupe_tree(resolved)
    renumber(resolved)

    picture.append(resolved)
    renumber(picture)

    for w in warnings[:30]:
        print(f'WARNING: {w}')
    if len(warnings) > 30:
        print(f'... and {len(warnings) - 30} more warnings')
    print(f'Total warnings: {len(warnings)}')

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

    # Verify some substituted variables
    vars_found = set()
    for tag in ('ProjectVar', 'SymVarName'):
        for e in resolved.iter(tag):
            if e.text:
                vars_found.add(e.text)
    print(f'Unique variables: {len(vars_found)}')
    for v in sorted(vars_found)[:20]:
        print(f'  {v}')

    # Verify ExpProp application
    tooltips = [e.text for e in resolved.iter('Tooltip') if e.text and '@Stirrer@' in e.text]
    print(f'Tooltips containing @Stirrer@: {len(tooltips)}')
    for t in tooltips[:8]:
        print(f'  {t}')


if __name__ == '__main__':
    main()
