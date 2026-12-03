"""Local archival merging of CityJSON models with CityObjectGroups.

The regular :meth:`cjio.cityjson.CityJSON.merge` merges City Objects by their
identifier.  An inspection archive cannot do that: two departments may use the
same group identifier for unrelated scopes.  This module keeps every object
addressable as ``(volume, identifier)`` and only identifies two group objects
when an authorised cross-volume pairing says so.

The output group graph is the quotient graph of all original group relations.
No original relation is discarded to make a plan appear acyclic: invalid plans
are rejected (and reported), and the cheapest valid subset of the signed
pairings is used instead.
"""

import copy
import math
import os
from collections import OrderedDict

GROUP_TYPE = "CityObjectGroup"


class ArchiveMergeError(ValueError):
    """Base class for errors raised by the archival merge."""


class PlanError(ArchiveMergeError):
    """A signed group-pair plan is malformed."""


class GroupCycleError(ArchiveMergeError):
    """A requested group-pair plan would close a cycle."""

    def __init__(self, message, cycle=None, relations=None, pairs=None):
        super().__init__(message)
        self.message = message
        self.cycle = cycle or []
        self.relations = relations or []
        self.pairs = pairs or []

    def __str__(self):
        return self.message


def _auto_label(index):
    if 0 <= index < 26:
        return chr(ord("A") + index)
    return "V{}".format(index + 1)


def _looks_like_model(value):
    if isinstance(value, dict) and "CityObjects" in value:
        return True
    return hasattr(value, "j")


def _model_path(value):
    if isinstance(value, (str, os.PathLike)):
        return os.fspath(value)
    return getattr(value, "path", None)


def _model_dict(value):
    if isinstance(value, (str, os.PathLike)):
        from cjio import cityjson

        with open(os.fspath(value), "r", encoding="utf-8-sig") as f:
            return cityjson.reader(f).j
    if hasattr(value, "j"):
        return value.j
    if isinstance(value, dict):
        return value
    raise PlanError("Expected a CityJSON model, got {!r}".format(type(value)))


def _unique_label(label, used):
    candidate = str(label)
    if candidate not in used:
        used.add(candidate)
        return candidate
    i = 2
    while "{}__{}".format(candidate, i) in used:
        i += 1
    candidate = "{}__{}".format(candidate, i)
    used.add(candidate)
    return candidate


def _normalise_archives(archives):
    """Return ``[(label, cityjson_dict)]`` for the archives in ``archives``.

    Labels may be given explicitly (mapping or ``(label, model)`` pairs), or
    are derived from the file basename / from the position (A, B, ...).
    """
    if isinstance(archives, (str, os.PathLike)):
        archives = [archives]
    elif _looks_like_model(archives):
        archives = [archives]
    entries = []
    if isinstance(archives, dict):
        for label, model in archives.items():
            entries.append((label, model))
    else:
        for i, item in enumerate(archives):
            if (
                isinstance(item, (tuple, list))
                and len(item) == 2
                and isinstance(item[0], (str, os.PathLike))
                and _looks_like_model(item[1])
            ):
                entries.append((item[0], item[1]))
            else:
                entries.append((None, item))

    used = set()
    result = []
    for i, (label, model) in enumerate(entries):
        j = _model_dict(model)
        if not isinstance(j, dict) or "CityObjects" not in j:
            raise PlanError("Archive {!r} is not a CityJSON model".format(label))
        if label is None:
            path = _model_path(model)
            if path:
                label = os.path.basename(path).split(".")[0]
            else:
                label = _auto_label(i)
        label = _unique_label(label, used)
        jcopy = copy.deepcopy(j)
        jcopy.setdefault("CityObjects", {})
        jcopy.setdefault("vertices", [])
        result.append((label, jcopy))
    if len(result) == 0:
        raise PlanError("At least one archive is required")
    return result


def _volume_indices(labels):
    return {label: i for i, label in enumerate(labels)}


def _resolve_volume(value, labels, indices):
    if isinstance(value, bool):
        raise PlanError("Invalid volume reference {!r}".format(value))
    if isinstance(value, int):
        if value < 0 or value >= len(labels):
            raise PlanError("Volume index {} is out of range".format(value))
        return labels[value]
    text = str(value)
    if text in indices:
        return text
    # -- allow a file basename or path to be used instead of a label
    base = os.path.basename(text)
    base_noext = str(base).split(".")[0]
    if base_noext in indices:
        return base_noext
    for label in labels:
        if os.path.basename(label) == base or label.startswith(text + "__"):
            return label
    try:
        i = int(text)
    except ValueError:
        i = None
    if i is not None and 0 <= i < len(labels):
        return labels[i]
    raise PlanError(
        "Unknown archive {!r}; labels are {}".format(value, ", ".join(labels))
    )


def _resolve_group_ref(ref, labels, indices, volumes):
    """Resolve a group reference to ``(volume, id)``.

    Accepted forms are ``(volume, id)``, ``"volume:id"``, ``"volume/id"`` and
    a mapping with ``volume``/``archive``/``source`` plus ``id``/``group``.
    """
    if isinstance(ref, dict):
        volume = None
        for key in ("volume", "archive", "source", "label", "file"):
            if key in ref:
                volume = ref[key]
                break
        gid = None
        for key in ("id", "group", "group_id", "cityobject", "city_object"):
            if key in ref:
                gid = ref[key]
                break
        if volume is None or gid is None:
            # -- a one-item mapping {"A": "p"} is also accepted
            if len(ref) == 1:
                volume, gid = next(iter(ref.items()))
            else:
                raise PlanError("Group reference {!r} needs a volume and id".format(ref))
        label = _resolve_volume(volume, labels, indices)
        gid = str(gid)
        if gid not in volumes[label]["CityObjects"]:
            raise PlanError(
                "Group {!r} does not exist in archive {!r}".format(gid, label)
            )
        return (label, gid)

    if isinstance(ref, (tuple, list)):
        if len(ref) == 2:
            label = _resolve_volume(ref[0], labels, indices)
            gid = str(ref[1])
            if gid not in volumes[label]["CityObjects"]:
                raise PlanError(
                    "Group {!r} does not exist in archive {!r}".format(gid, label)
                )
            return (label, gid)
        raise PlanError("Group reference {!r} must have two items".format(ref))

    text = str(ref)
    for sep in ("::", ":", "|", "/"):
        if sep in text:
            head, tail = text.rsplit(sep, 1)
            try:
                label = _resolve_volume(head, labels, indices)
            except PlanError:
                continue
            gid = str(tail)
            if gid not in volumes[label]["CityObjects"]:
                raise PlanError(
                    "Group {!r} does not exist in archive {!r}".format(gid, label)
                )
            return (label, gid)

    # -- no volume in the reference: only accept an unambiguous identifier
    matches = []
    for label in labels:
        if text in volumes[label]["CityObjects"]:
            matches.append((label, text))
    if len(matches) == 1:
        return matches[0]
    if len(matches) == 0:
        raise PlanError("No group has identifier {!r}".format(text))
    raise PlanError(
        "Group identifier {!r} is ambiguous; use 'volume:id'".format(text)
    )


def _fee_from(mapping, default=0.0):
    for key in (
        "fee",
        "review_fee",
        "reviewFee",
        "review-cost",
        "review_cost",
        "cost",
        "penalty",
        "not_merged_fee",
        "unmerged_fee",
    ):
        if key in mapping:
            return float(mapping[key])
    return float(default)


def _pair_refs(mapping):
    for key in ("pair", "groups", "group_pair", "candidates"):
        if key in mapping:
            value = mapping[key]
            if isinstance(value, str):
                left, right = _split_pair_text(value)
                return left, right
            if isinstance(value, (tuple, list)) and len(value) >= 2:
                return value[0], value[1]
    for left_key, right_key in (
        ("a", "b"),
        ("left", "right"),
        ("first", "second"),
        ("source", "target"),
        ("from", "to"),
    ):
        if left_key in mapping and right_key in mapping:
            return mapping[left_key], mapping[right_key]
    raise PlanError("Group-pair specification {!r} has no two endpoints".format(mapping))


def _split_pair_text(text):
    for sep in ("=", "<->", "~", "|"):
        if sep in text:
            left, right = text.split(sep, 1)
            left = left.strip()
            right = right.strip()
            if ":" in left and ":" in right:
                return left, right
    raise PlanError(
        "A group pair must look like 'volume:id=volume:id', got {!r}".format(text)
    )


def _parse_pair_spec(spec, labels, indices, volumes):
    """Return ``(left_key, right_key, fee, name)`` for one candidate pair."""
    fee = 0.0
    name = None
    if isinstance(spec, dict):
        left, right = _pair_refs(spec)
        fee = _fee_from(spec)
        for key in ("name", "merged_id", "group_id", "new_id"):
            if key in spec:
                name = str(spec[key])
                break
    elif isinstance(spec, (tuple, list)):
        if len(spec) == 2 and isinstance(spec[1], (int, float)) and not isinstance(
            spec[1], bool
        ):
            left, right = _split_pair_text(spec[0])
            fee = spec[1]
        elif len(spec) == 2:
            left, right = spec
        elif len(spec) == 3:
            left, right, fee = spec
        elif len(spec) == 4:
            # -- (volume, id, volume, id) or (left, right, fee, name)
            if (
                _is_volume_like(spec[0], labels, indices)
                and _is_volume_like(spec[2], labels, indices)
            ):
                left = (spec[0], spec[1])
                right = (spec[2], spec[3])
            else:
                left, right, fee, name = spec
        elif len(spec) == 5:
            left = (spec[0], spec[1])
            right = (spec[2], spec[3])
            fee = spec[4]
        else:
            raise PlanError("Group-pair tuple {!r} has an unsupported length".format(spec))
    else:
        raise PlanError("Unsupported group-pair specification {!r}".format(spec))

    lkey = _resolve_group_ref(left, labels, indices, volumes)
    rkey = _resolve_group_ref(right, labels, indices, volumes)
    if lkey == rkey:
        raise PlanError("A group cannot be paired with itself: {!r}".format(lkey))
    if lkey[0] == rkey[0]:
        raise PlanError(
            "Group pairs must be cross-volume: {!r} and {!r}".format(lkey, rkey)
        )
    for key in (lkey, rkey):
        co = volumes[key[0]]["CityObjects"][key[1]]
        if co.get("type") != GROUP_TYPE:
            raise PlanError(
                "Object {!r}:{!r} is {!r}, not a CityObjectGroup".format(
                    key[0], key[1], co.get("type")
                )
            )
    return lkey, rkey, float(fee), name


def _is_volume_like(value, labels, indices):
    if isinstance(value, int) and not isinstance(value, bool):
        return 0 <= value < len(labels)
    text = str(value)
    if text in indices:
        return True
    return str(os.path.basename(text)).split(".")[0] in indices


def _plan_entries(plan, pairs, fees):
    raw = plan if plan is not None else pairs
    if raw is None:
        return []
    if isinstance(raw, dict):
        for key in ("pairs", "permits", "licences", "licenses", "groups", "plans"):
            if key in raw:
                raw = raw[key]
                break
        else:
            raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raw = [raw]

    entries = []
    for i, spec in enumerate(raw):
        if fees is None:
            entries.append((spec, None))
            continue
        if isinstance(fees, dict):
            entry_fee = None
            for key in (i, str(i), spec if isinstance(spec, str) else None):
                if key is not None and key in fees:
                    entry_fee = fees[key]
                    break
            entries.append((spec, entry_fee))
        elif isinstance(fees, (list, tuple)):
            entries.append((spec, fees[i] if i < len(fees) else None))
        else:
            entries.append((spec, fees))
    return entries


def _parse_plan(plan, pairs, fees, labels, volumes):
    indices = _volume_indices(labels)
    parsed = []
    seen = {}
    for i, (spec, extra_fee) in enumerate(_plan_entries(plan, pairs, fees)):
        try:
            left, right, fee, name = _parse_pair_spec(spec, labels, indices, volumes)
        except PlanError:
            raise
        if extra_fee is not None:
            fee = float(extra_fee)
        # -- canonical order: keep the earlier archive as the representative
        if indices[right[0]] < indices[left[0]]:
            left, right = right, left
        for key in (left, right):
            if key in seen:
                raise PlanError(
                    "Group {!r}:{!r} appears in more than one candidate pair "
                    "(pairs {} and {})".format(key[0], key[1], seen[key], i)
                )
            seen[key] = i
        parsed.append(
            {
                "index": i,
                "left": left,
                "right": right,
                "fee": fee,
                "name": name,
            }
        )
    return parsed


# ---------------------------------------------------------------------------
# Graph helpers
# ---------------------------------------------------------------------------
def _format_node(key):
    return "{}:{}".format(key[0], key[1])


def _format_relation(rel):
    return "{} -> {}".format(_format_node(rel[0]), _format_node(rel[1]))


def _format_pair(pair):
    return "{} + {}".format(
        _format_node((pair["left"][0], pair["left"][1])),
        _format_node((pair["right"][0], pair["right"][1])),
    )


def _ordered_relation_map(volumes):
    """Collect relations as ``(parent, child)`` pairs, preserving first order."""
    relations = OrderedDict()
    for label, j in volumes.items():
        cos = j.get("CityObjects", {})
        for pid, co in cos.items():
            for cid in co.get("children", []) or []:
                cid = str(cid)
                if cid in cos and cid != pid:
                    relations.setdefault(((label, str(pid)), (label, cid)), None)
        for cid, co in cos.items():
            for pid in co.get("parents", []) or []:
                pid = str(pid)
                if pid in cos and pid != cid:
                    relations.setdefault(((label, pid), (label, str(cid))), None)
            if co.get("type") == GROUP_TYPE:
                for cid2 in co.get("members", []) or []:
                    cid2 = str(cid2)
                    if cid2 in cos and cid2 != cid:
                        relations.setdefault(((label, str(cid)), (label, cid2)), None)
    return list(relations)


def _class_map(all_keys, adopted):
    """Map each original node to its quotient representative.

    Candidate pairs are disjoint by contract, so each pair simply identifies
    its two endpoints; there is no transitive chain of identifications.
    """
    classes = {}
    for pair in adopted:
        left = pair["left"]
        right = pair["right"]
        classes[left] = left
        classes[right] = left
    for key in all_keys:
        classes.setdefault(key, key)
    return classes


def _quotient_edges(relations, classes):
    edges = OrderedDict()
    for relation in relations:
        p = classes.get(relation[0], relation[0])
        c = classes.get(relation[1], relation[1])
        if p == c:
            # -- identifying these two nodes makes one of their known
            # -- relations a self-loop; report the original relation
            edges.setdefault((p, c), relation)
        else:
            edges.setdefault((p, c), relation)
    return edges


def _node_sort_key(node):
    if isinstance(node, (tuple, list)):
        return (str(node[0]),) + tuple(str(x) for x in node[1:])
    return (str(node),)


def _find_cycle(edges):
    """Find one directed cycle.

    Returns ``(cycle_nodes, cycle_relations)`` or ``None``.  ``edges`` maps
    ``(parent, child)`` to one representative original relation.
    """
    from collections import defaultdict

    adj = defaultdict(list)
    for (p, c), relation in edges.items():
        adj[p].append((c, relation))

    color = {}
    node_stack = []
    relation_stack = []
    result = []

    def dfs(u, via):
        # ``via`` is the original relation by which we entered ``u``.
        color[u] = 1
        node_stack.append(u)
        relation_stack.append(via)
        for v, relation in adj.get(u, []):
            if color.get(v, 0) == 0:
                if dfs(v, relation):
                    return True
            elif color.get(v, 0) == 1:
                idx = node_stack.index(v)
                result.append(
                    (
                        list(node_stack[idx:]) + [v],
                        list(relation_stack[idx + 1 :]) + [relation],
                    )
                )
                return True
        node_stack.pop()
        relation_stack.pop()
        color[u] = 2
        return False

    for node in sorted(
        {p for (p, _) in edges} | {c for (_, c) in edges},
        key=_node_sort_key,
    ):
        if color.get(node, 0) == 0:
            if dfs(node, None):
                return result[0]
    return None


def _cycle_pairs(cycle_nodes, adopted, classes):
    """Candidate pairs whose identification participates in the cycle."""
    on_cycle = set(cycle_nodes)
    pairs = []
    for pair in adopted:
        c = classes.get(pair["left"], pair["left"])
        if c in on_cycle:
            pairs.append(pair)
    return pairs


def _cycle_message(cycle_nodes, cycle_relations, pairs):
    rels = "; ".join(_format_relation(r) for r in cycle_relations)
    combines = "; ".join(_format_pair(p) for p in pairs) or "(none)"
    path = " -> ".join(_format_node(n) for n in cycle_nodes)
    return (
        "The group-pair plan creates a cycle back to an ancestor: {}. "
        "Original relations causing it: {}. Merge choices causing it: {}."
    ).format(path, rels, combines)


def _validate_quotient(relations, adopted, all_keys, strict=True):
    """Return the cycle (if any) of the quotient graph."""
    classes = _class_map(all_keys, adopted)
    edges = _quotient_edges(relations, classes)
    cycle = _find_cycle(edges)
    if cycle is None:
        return None
    nodes, rels = cycle
    pairs = _cycle_pairs(nodes, adopted, classes)
    return nodes, rels, pairs


# ---------------------------------------------------------------------------
# Plan selection
# ---------------------------------------------------------------------------
def _select_pairs(candidates, relations, all_keys):
    """Choose the cheapest valid set of pair identifications.

    The price of a plan is the sum of the review fees for the permissions it
    does *not* use.  Original relations are never deleted, so a plan is valid
    exactly when its quotient graph is acyclic.  Keeping a permission can only
    add identifications (and edges), hence dropping pairs is monotone and the
    branch-and-bound search below is exact.
    """
    if not candidates:
        return [], 0.0

    active_relations = list(relations)
    best = {"dropped": None, "cost": None}

    def search(dropped):
        current = sum(candidates[i]["fee"] for i in dropped)
        if best["cost"] is not None and current >= best["cost"]:
            return
        adopted = [p for i, p in enumerate(candidates) if i not in dropped]
        invalid = _validate_quotient(active_relations, adopted, all_keys)
        if invalid is None:
            best["dropped"] = frozenset(dropped)
            best["cost"] = current
            return
        nodes, rels, pairs = invalid
        if not pairs:
            return
        for pair in pairs:
            idx = pair["index"]
            if idx not in dropped:
                search(dropped | {idx})

    search(frozenset())
    if best["dropped"] is None:
        # -- No subset works: the original (or unmodified) graph is cyclic.
        invalid = _validate_quotient(active_relations, candidates, all_keys)
        if invalid is None:  # pragma: no cover - defensive
            return [], 0.0
        nodes, rels, pairs = invalid
        raise GroupCycleError(
            _cycle_message(nodes, rels, pairs),
            cycle=nodes,
            relations=rels,
            pairs=pairs,
        )
    adopted = [p for i, p in enumerate(candidates) if i not in best["dropped"]]
    return adopted, best["cost"]


def _pairs_from_mapping(mapping):
    if not isinstance(mapping, dict):
        return None
    if any(
        k in mapping
        for k in (
            "pairs",
            "permits",
            "permissions",
            "licences",
            "licenses",
            "signed",
            "approved",
            "plan",
        )
    ):
        return None
    spec_keys = {"pair", "groups", "a", "b", "left", "right", "fee", "review_fee"}
    if any(k in mapping for k in spec_keys):
        return None
    result = []
    for key, value in mapping.items():
        if isinstance(key, str) and isinstance(value, (int, float)):
            left, right = _split_pair_text(key)
            result.append({"groups": [left, right], "fee": value})
        else:
            result.append({"pair": key, "fee": value})
    return result


def _normalise_permit_list(raw):
    if raw is None:
        return []
    mapped = _pairs_from_mapping(raw)
    if mapped is not None:
        return mapped
    if isinstance(raw, dict):
        for key in (
            "pairs",
            "permits",
            "permissions",
            "licences",
            "licenses",
            "signed",
            "approved",
            "plan",
        ):
            if key in raw:
                return _normalise_permit_list(raw[key])
        return [raw]
    if not isinstance(raw, (list, tuple)):
        return [raw]
    return list(raw)


# ---------------------------------------------------------------------------
# JSON construction
# ---------------------------------------------------------------------------
def _precision_of(j, default=3):
    transform = j.get("transform")
    if not transform:
        return None
    scale = abs(float(transform["scale"][0]))
    if scale <= 0:
        return default
    return int(math.ceil(abs(math.log(scale, 10)) + 1e-9))


def _decompress_inplace(j):
    transform = j.get("transform")
    if not transform:
        return
    scale = transform["scale"]
    translate = transform["translate"]
    for v in j["vertices"]:
        v[0] = (v[0] * scale[0]) + translate[0]
        v[1] = (v[1] * scale[1]) + translate[1]
        v[2] = (v[2] * scale[2]) + translate[2]
    del j["transform"]


def _offset_indices(values, offset):
    for i, value in enumerate(values):
        if isinstance(value, list):
            _offset_indices(value, offset)
        elif value is not None:
            values[i] = value + offset


def _offset_texture_values(values, toffset, voffset):
    for i, value in enumerate(values):
        if isinstance(value, list):
            _offset_texture_values(value, toffset, voffset)
        elif value is not None:
            values[i] = value + (toffset if i == 0 else voffset)


def _merge_appearance(out_j, src_j):
    appearance = src_j.get("appearance")
    if not appearance:
        return
    out_appearance = out_j.setdefault("appearance", {})
    if "materials" in appearance:
        out_appearance.setdefault("materials", []).extend(
            copy.deepcopy(appearance["materials"])
        )
    if "textures" in appearance:
        out_appearance.setdefault("textures", []).extend(
            copy.deepcopy(appearance["textures"])
        )
    if "vertices-texture" in appearance:
        out_appearance.setdefault("vertices-texture", []).extend(
            copy.deepcopy(appearance["vertices-texture"])
        )


def _merge_templates(out_j, src_j):
    templates = src_j.get("geometry-templates")
    if not templates:
        return None
    out_templates = out_j.setdefault(
        "geometry-templates", {"templates": [], "vertices-templates": []}
    )
    template_offset = len(out_templates["templates"])
    vertex_offset = len(out_templates["vertices-templates"])
    for t in templates.get("templates", []):
        tcopy = copy.deepcopy(t)
        _offset_indices(tcopy.get("boundaries", []), vertex_offset)
        out_templates["templates"].append(tcopy)
    out_templates["vertices-templates"].extend(
        copy.deepcopy(templates.get("vertices-templates", []))
    )
    return {"templates": template_offset, "vertices": vertex_offset}


def _offset_geometry_indices(
    geom, vertex_offset, material_offset, texture_offset, texture_vertex_offset, template
):
    if "boundaries" in geom:
        _offset_indices(geom["boundaries"], vertex_offset)
    if "material" in geom:
        for material in geom["material"].values():
            if "values" in material:
                _offset_indices(material["values"], material_offset)
            elif "value" in material:
                material["value"] = material["value"] + material_offset
    if "texture" in geom:
        for texture in geom["texture"].values():
            if "values" in texture:
                _offset_texture_values(
                    texture["values"], texture_offset, texture_vertex_offset
                )
    if geom.get("type") == "GeometryInstance" and template is not None:
        geom["template"] = geom.get("template", 0) + template["templates"]
    # -- a GeometryInstance has its anchor in the CityJSON vertices; the
    # -- template boundaries are already offset when templates are merged


def _canonical_name_sources(names):
    if not names:
        return {}
    if isinstance(names, dict):
        result = {}
        for key, value in names.items():
            if isinstance(key, (tuple, list)) and len(key) == 2:
                result[_format_node((str(key[0]), str(key[1])))] = str(value)
            else:
                result[str(key)] = str(value)
        return result
    raise PlanError("names must be a mapping of group references to new IDs")


def _name_for_class(rep, explicit_names, labels):
    # -- only archive-qualified keys are honoured; a bare identifier would
    # -- silently rename an unrelated same-named group
    key_texts = [
        _format_node(rep),
        "{}:{}".format(rep[0], rep[1]),
    ]
    for text in key_texts:
        if text in explicit_names:
            return explicit_names[text]
    return None


def _assign_output_ids(all_keys, classes, explicit_names, labels):
    order = []
    seen = set()
    for key in all_keys:
        c = classes.get(key, key)
        if c not in seen:
            seen.add(c)
            order.append(c)
    used = set()
    out_ids = {}
    for rep in order:
        base = _name_for_class(rep, explicit_names, labels)
        if base is None:
            base = rep[1]
        candidate = str(base)
        if candidate not in used:
            out_ids[rep] = candidate
            used.add(candidate)
            continue
        suffixed = "{}__{}".format(candidate, rep[0])
        candidate2 = suffixed
        i = 2
        while candidate2 in used:
            candidate2 = "{}__{}".format(suffixed, i)
            i += 1
        out_ids[rep] = candidate2
        used.add(candidate2)
    return out_ids


def _resolve_cancelled(specs, labels, indices, volumes, relations):
    if not specs:
        return []
    if isinstance(specs, dict):
        specs = [specs]
    cancelled = []
    for spec in specs:
        if isinstance(spec, dict):
            volume = spec.get("volume", spec.get("archive", spec.get("label")))
            parent = spec.get("parent", spec.get("from"))
            child = spec.get("child", spec.get("to"))
            if volume is None or parent is None or child is None:
                raise PlanError("Cancelled relation {!r} is incomplete".format(spec))
            pkey = _resolve_group_or_object(
                (volume, parent), labels, indices, volumes
            )
            ckey = _resolve_group_or_object(
                (volume, child), labels, indices, volumes
            )
        elif isinstance(spec, str):
            if "->" not in spec:
                raise PlanError(
                    "Cancelled relation {!r} must look like 'A:p->A:c'".format(spec)
                )
            left, right = spec.split("->", 1)
            pkey = _resolve_group_ref(left.strip(), labels, indices, volumes)
            ckey = _resolve_group_ref(right.strip(), labels, indices, volumes)
        elif isinstance(spec, (tuple, list)):
            if len(spec) == 4:
                pkey = _resolve_group_or_object(
                    (spec[0], spec[1]), labels, indices, volumes
                )
                ckey = _resolve_group_or_object(
                    (spec[2], spec[3]), labels, indices, volumes
                )
            elif len(spec) == 3:
                # -- (volume, parent, child) in one archive
                pkey = _resolve_group_or_object(
                    (spec[0], spec[1]), labels, indices, volumes
                )
                ckey = _resolve_group_or_object(
                    (spec[0], spec[2]), labels, indices, volumes
                )
            elif len(spec) == 2 and isinstance(spec[0], (tuple, list)):
                pkey = _resolve_group_or_object(
                    tuple(spec[0]), labels, indices, volumes
                )
                ckey = _resolve_group_or_object(
                    tuple(spec[1]), labels, indices, volumes
                )
            else:
                raise PlanError("Cancelled relation {!r} is malformed".format(spec))
        else:
            raise PlanError("Cancelled relation {!r} is malformed".format(spec))
        if (pkey, ckey) not in relations:
            raise PlanError(
                "Cancelled relation {} does not exist in the archives".format(
                    _format_relation((pkey, ckey))
                )
            )
        cancelled.append((pkey, ckey))
    return cancelled


def _resolve_group_or_object(ref, labels, indices, volumes):
    label = _resolve_volume(ref[0], labels, indices)
    oid = str(ref[1])
    if oid not in volumes[label]["CityObjects"]:
        raise PlanError("Object {!r} does not exist in archive {!r}".format(oid, label))
    return (label, oid)


def _copy_metadata(out_j, base_j, labels, volumes):
    if "metadata" in base_j:
        out_j["metadata"] = copy.deepcopy(base_j["metadata"])
    else:
        out_j["metadata"] = {}
    out_j["metadata"].pop("geographicalExtent", None)


def _copy_extra_properties(out_j, base_j):
    known = {
        "type",
        "version",
        "extensions",
        "transform",
        "metadata",
        "CityObjects",
        "vertices",
        "appearance",
        "geometry-templates",
    }
    for key, value in base_j.items():
        if key not in known:
            out_j[key] = copy.deepcopy(value)
    if "extensions" in base_j:
        out_j["extensions"] = copy.deepcopy(base_j["extensions"])


def _merge_one(
    archives,
    pairs=None,
    permits=None,
    fees=None,
    cancelled=None,
    names=None,
    require_all=False,
    compress_digits=None,
    output_version=None,
):
    labels_models = _normalise_archives(archives)
    labels = [label for label, _ in labels_models]
    volumes = OrderedDict(labels_models)
    indices = _volume_indices(labels)

    raw_plan = permits if permits is not None else pairs
    plan_items = _normalise_permit_list(raw_plan)
    candidates = _parse_plan(plan_items, None, fees, labels, volumes)
    # -- apply overloaded fees by position when a simple list is given
    if fees is not None and not isinstance(fees, (dict, list, tuple)) and plan_items:
        for c in candidates:
            c["fee"] = float(fees)
    elif isinstance(fees, (list, tuple)) and len(fees) == len(candidates):
        for c, fee in zip(candidates, fees):
            c["fee"] = float(fee)

    relations = _ordered_relation_map(volumes)
    relation_set = set(relations)
    cancelled_rel = _resolve_cancelled(
        cancelled, labels, indices, volumes, relation_set
    )
    active_relations = [r for r in relations if r not in set(cancelled_rel)]

    all_keys = []
    for label in labels:
        for oid in volumes[label]["CityObjects"]:
            all_keys.append((label, str(oid)))

    adopted, review_cost = _select_pairs(candidates, active_relations, all_keys)
    if require_all:
        invalid = _validate_quotient(active_relations, candidates, all_keys)
        if invalid is not None:
            nodes, rels, hurting = invalid
            raise GroupCycleError(
                _cycle_message(nodes, rels, hurting),
                cycle=nodes,
                relations=rels,
                pairs=hurting,
            )
        adopted, review_cost = candidates, 0.0

    classes = _class_map(all_keys, adopted)
    explicit_names = _canonical_name_sources(names)
    for pair in adopted:
        if pair.get("name"):
            rep = classes[pair["left"]]
            explicit_names.setdefault(_format_node(rep), pair["name"])
    out_ids = _assign_output_ids(
        all_keys, classes, explicit_names, labels
    )

    precision = compress_digits
    if precision is None:
        precisions = [_precision_of(j) for _, j in labels_models]
        if all(p is not None for p in precisions):
            precision = max(precisions)
        else:
            precision = None

    out_j = {
        "type": "CityJSON",
        "version": output_version or volumes[labels[0]].get("version", "2.0"),
        "CityObjects": {},
        "vertices": [],
    }
    _copy_metadata(out_j, volumes[labels[0]], labels, volumes)
    _copy_extra_properties(out_j, volumes[labels[0]])

    # -- appearance and templates need global offsets per archive
    material_offset = 0
    texture_offset = 0
    prepared = {}
    for label in labels:
        src = volumes[label]
        src = copy.deepcopy(src)
        _decompress_inplace(src)
        voffset = len(out_j["vertices"])
        out_j["vertices"].extend(copy.deepcopy(src.get("vertices", [])))

        # -- appearance offsets are based on the output so far
        material_offset = len(out_j.get("appearance", {}).get("materials", []))
        texture_offset = len(out_j.get("appearance", {}).get("textures", []))
        tex_voffset = len(out_j.get("appearance", {}).get("vertices-texture", []))
        _merge_appearance(out_j, src)

        template = _merge_templates(out_j, src)
        for oid, co in src.get("CityObjects", {}).items():
            ccopy = copy.deepcopy(co)
            ccopy.pop("children", None)
            ccopy.pop("parents", None)
            ccopy.pop("members", None)
            for geom in ccopy.get("geometry", []) or []:
                _offset_geometry_indices(
                    geom,
                    voffset,
                    material_offset,
                    texture_offset,
                    tex_voffset,
                    template,
                )
            prepared[(label, str(oid))] = ccopy

    # -- rebuild relations from the active original evidence only
    out_children = {}
    out_parents = {}
    relation_map = {}
    for pid, cid in active_relations:
        out_p = out_ids[classes.get(pid, pid)]
        out_c = out_ids[classes.get(cid, cid)]
        relation_map[(pid, cid)] = (out_p, out_c)
        out_children.setdefault(out_p, [])
        out_parents.setdefault(out_c, [])
        if out_c not in out_children[out_p]:
            out_children[out_p].append(out_c)
        if out_p not in out_parents[out_c]:
            out_parents[out_c].append(out_p)

    for rep in _assignment_order(all_keys, classes):
        ccopy = prepared[rep]
        new_id = out_ids[rep]
        if new_id in out_children:
            ccopy["children"] = list(out_children[new_id])
        if new_id in out_parents:
            ccopy["parents"] = list(out_parents[new_id])
        out_j["CityObjects"][new_id] = ccopy

    # -- object map: every original address points at a real output object
    object_map = {}
    for key in all_keys:
        object_map[key] = out_ids[classes.get(key, key)]

    # -- final self-check: quotient must be acyclic and every relation
    # -- resolves to two actual output objects
    final_invalid = _validate_quotient(active_relations, adopted, all_keys)
    if final_invalid is not None:  # pragma: no cover - defensive
        nodes, rels, hurting = final_invalid
        raise GroupCycleError(
            _cycle_message(nodes, rels, hurting),
            cycle=nodes,
            relations=rels,
            pairs=hurting,
        )
    for relation, (out_p, out_c) in relation_map.items():
        if out_p not in out_j["CityObjects"]:
            raise ArchiveMergeError(
                "Output parent {!r} is missing for relation {}".format(
                    out_p, _format_relation(relation)
                )
            )
        if out_c not in out_j["CityObjects"]:
            raise ArchiveMergeError(
                "Output child {!r} is missing for relation {}".format(
                    out_c, _format_relation(relation)
                )
            )

    # -- the two pieces of evidence must agree in the output as well
    for out_id, co in out_j["CityObjects"].items():
        for cid in co.get("children", []):
            child = out_j["CityObjects"].get(cid)
            if child is None or out_id not in child.get("parents", []):
                raise ArchiveMergeError(
                    "Asymmetric children/parents at {!r} -> {!r}".format(out_id, cid)
                )
        for pid in co.get("parents", []):
            parent = out_j["CityObjects"].get(pid)
            if parent is None or out_id not in parent.get("children", []):
                raise ArchiveMergeError(
                    "Asymmetric parents/children at {!r} -> {!r}".format(out_id, pid)
                )

    if precision is not None and len(out_j["vertices"]) > 0:
        from cjio.cityjson import CityJSON

        tmp = CityJSON(j=out_j)
        tmp.compress(precision)
        out_j = tmp.j
    out_j.setdefault("metadata", {})
    _set_extent(out_j)
    if output_version:
        out_j["version"] = output_version

    result = ArchiveMergeResult(
        j=out_j,
        labels=labels,
        volumes=volumes,
        candidates=candidates,
        adopted=adopted,
        declined=[p for p in candidates if p not in adopted],
        review_cost=review_cost,
        object_map=object_map,
        relation_map=relation_map,
        cancelled=cancelled_rel,
        classes=classes,
        out_ids=out_ids,
        active_relations=active_relations,
    )
    return result


def _assignment_order(all_keys, classes):
    order = []
    seen = set()
    for key in all_keys:
        c = classes.get(key, key)
        if c not in seen:
            seen.add(c)
            order.append(c)
    return order


def _set_extent(j):
    vertices = j.get("vertices", [])
    if not vertices:
        j.setdefault("metadata", {})["geographicalExtent"] = [0, 0, 0, 0, 0, 0]
        return
    if "transform" in j:
        scale = j["transform"]["scale"]
        translate = j["transform"]["translate"]
        xs = [v[0] * scale[0] + translate[0] for v in vertices]
        ys = [v[1] * scale[1] + translate[1] for v in vertices]
        zs = [v[2] * scale[2] + translate[2] for v in vertices]
    else:
        xs = [v[0] for v in vertices]
        ys = [v[1] for v in vertices]
        zs = [v[2] for v in vertices]
    j["metadata"]["geographicalExtent"] = [
        min(xs),
        min(ys),
        min(zs),
        max(xs),
        max(ys),
        max(zs),
    ]


# ---------------------------------------------------------------------------
# Public result and API
# ---------------------------------------------------------------------------
class ArchiveMergeResult:
    """The archival merge result.

    ``relation_map`` maps every retained original relation ``((volume, parent),
    (volume, child))`` to the actual output ``(parent_id, child_id)``.
    ``object_map`` maps every original ``(volume, id)`` to its output id.
    ``adopted`` and ``declined`` are the selected and rejected candidate pairs;
    ``review_cost`` is the review fee for the declined permissions.
    """

    def __init__(
        self,
        j,
        labels,
        volumes,
        candidates,
        adopted,
        declined,
        review_cost,
        object_map,
        relation_map,
        cancelled,
        classes,
        out_ids,
        active_relations,
    ):
        self.j = j
        self.labels = labels
        self.volumes = volumes
        self.candidates = candidates
        self.adopted = adopted
        self.declined = declined
        self.review_cost = review_cost
        self.object_map = object_map
        self.relation_map = relation_map
        self.cancelled = cancelled
        self.classes = classes
        self.out_ids = out_ids
        self.active_relations = active_relations

    def cityjson(self):
        from cjio.cityjson import CityJSON

        cm = CityJSON(j=self.j)
        return cm

    def read(self):
        """Return a ``CityJSON`` model loaded from the merged output."""
        return self.cityjson()

    def object_id(self, volume, oid):
        return self.object_map.get((volume, str(oid)))

    def lookup_relation(self, parent, child):
        """Return the output endpoints for one original relation.

        ``parent``/``child`` can be ``(volume, id)`` tuples or strings
        ``"volume:id"``.  Raises ``KeyError`` for a relation that no longer
        exists because it was explicitly cancelled.
        """
        pkey = _coerce_key(parent)
        ckey = _coerce_key(child)
        return self.relation_map[(pkey, ckey)]

    def has_relation(self):
        return bool(self.relation_map)

    def report(self):
        lines = []
        lines.append("Archives: {}".format(", ".join(self.labels)))
        for pair in self.adopted:
            lines.append(
                "merged: {} (review fee saved {})".format(
                    _format_pair(pair), pair["fee"]
                )
            )
        for pair in self.declined:
            lines.append(
                "declined: {} (review fee {})".format(_format_pair(pair), pair["fee"])
            )
        lines.append("review cost: {}".format(self.review_cost))
        return "\n".join(lines)


def _coerce_key(value):
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return (str(value[0]), str(value[1]))
    text = str(value)
    for sep in ("::", ":", "|", "/"):
        if sep in text:
            head, tail = text.rsplit(sep, 1)
            return (head, tail)
    raise PlanError(
        "Relation endpoint {!r} needs a volume, use '(volume, id)'".format(value)
    )


def merge_groups(
    archives,
    permits=None,
    fees=None,
    cancelled=None,
    names=None,
    require_all=False,
    compress_digits=None,
    output_version=None,
    pairs=None,
    revoked=None,
    all_pairs=None,
):
    """Merge archives for local group archival without dropping relations.

    Parameters
    ----------
    archives:
        Models (``CityJSON`` objects, CityJSON mappings or file paths) or
        ``(label, model)`` pairs / a mapping of labels to models.  Identifiers
        are always qualified by their archive.
    permits / pairs:
        Candidate cross-volume group pairs.  Each pair is disjoint, and each
        carries the review fee incurred when it is *not* adopted.
    fees:
        Optional fees by candidate position when permits are plain pairs.
    cancelled / revoked:
        Explicitly revoked relations, e.g. ``("B", "q", "p")`` or
        ``"B:q->B:p"``.  These are the only relations that are removed.
    names:
        Optional mapping from ``"volume:id"`` (or an output class) to the new
        group identifier.
    require_all / all_pairs:
        Adopt every candidate pair, raising ``GroupCycleError`` if they would
        create a group cycle instead of falling back to the cheapest valid set.
    """
    return _merge_one(
        archives,
        pairs=pairs,
        permits=permits,
        fees=fees,
        cancelled=cancelled if cancelled is not None else revoked,
        names=names,
        require_all=require_all or bool(all_pairs),
        compress_digits=compress_digits,
        output_version=output_version,
    )


def read_archives(paths, ignore_duplicate_keys=False):
    from cjio import cityjson

    models = []
    for path in paths:
        with open(path, "r", encoding="utf-8-sig") as f:
            models.append(cityjson.reader(f, ignore_duplicate_keys))
    return models


merge_archives = merge_groups
