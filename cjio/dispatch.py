"""Plan and write independent offline inspection packages.

An inspection package is a CityJSON file plus the local texture images that are
actually used by the CityObjects in that package.  A dispatch plan assigns every
work order to exactly one receiver.  Receivers have a fixed base register that is
always part of their package, and a byte quota that applies to the texture
attachments only (the CityJSON file itself is accounted separately).

The planner never writes a package while it is evaluating candidate assignments.
It indexes the source model once, searches the assignment space in memory, and
:func:`write_packages` writes only the final, independent packages.
"""

import hashlib
import json
import os
import posixpath
import re
import shutil

_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "k": 1000,
    "kb": 1000,
    "m": 1000**2,
    "mb": 1000**2,
    "g": 1000**3,
    "gb": 1000**3,
    "ki": 1024,
    "kib": 1024,
    "mi": 1024**2,
    "mib": 1024**2,
    "gi": 1024**3,
    "gib": 1024**3,
}


def parse_size(value):
    """Parse a byte count such as ``10 KiB``, ``9216`` or ``1.5 MB``."""
    if isinstance(value, bool):
        raise ValueError("Invalid size: %r" % (value,))
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str):
        raise ValueError("Invalid size: %r" % (value,))
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*", value)
    if match is None:
        raise ValueError("Invalid size: %r" % (value,))
    number = float(match.group(1))
    unit = match.group(2).lower()
    if unit not in _SIZE_UNITS:
        raise ValueError("Unknown size unit in %r" % (value,))
    return int(round(number * _SIZE_UNITS[unit]))


def _first(mapping, keys, default=None):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _as_id_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def normalize_manifest(manifest):
    """Return a normalized ``(receivers, orders)`` pair.

    The manifest can define receivers either as a mapping or as a list.  Field
    aliases are accepted so that a manifest can use either the short names used
    in the cjio documentation or the descriptive names of the specification.
    """
    if not isinstance(manifest, dict):
        raise ValueError("The dispatch manifest must be a JSON object")

    raw_receivers = _first(
        manifest, ("receivers", "reception_points", "points"), None
    )
    raw_orders = _first(manifest, ("orders", "work_orders", "jobs"), None)
    if raw_receivers is None or raw_orders is None:
        raise ValueError("The manifest needs both 'receivers' and 'orders'")

    receivers = []
    if isinstance(raw_receivers, dict):
        items = []
        for rid, config in raw_receivers.items():
            config = dict(config or {})
            config["id"] = rid
            items.append(config)
    else:
        items = list(raw_receivers)
    for config in items:
        if not isinstance(config, dict):
            raise ValueError("Each receiver must be an object")
        rid = _first(config, ("id", "name", "receiver"), None)
        if rid is None:
            raise ValueError("A receiver has no id")
        quota = _first(
            config,
            ("quota", "quota_bytes", "attachment_quota", "texture_quota"),
            None,
        )
        if quota is None:
            raise ValueError("Receiver %s has no attachment quota" % rid)
        base = _first(
            config,
            ("base", "base_objects", "register", "base_register"),
            [],
        )
        receivers.append(
            {
                "id": str(rid),
                "quota": parse_size(quota),
                "base": _as_id_list(base),
            }
        )

    orders = []
    for config in raw_orders:
        if not isinstance(config, dict):
            raise ValueError("Each order must be an object")
        oid = _first(config, ("id", "order", "order_id"), None)
        if oid is None:
            raise ValueError("An order has no id")
        allowed = _first(
            config,
            ("receivers", "allowed_receivers", "points", "allowed"),
            None,
        )
        if allowed is None:
            raise ValueError("Order %s has no allowed receivers" % oid)
        required = _first(
            config,
            ("required", "required_objects", "must_see", "objects"),
            [],
        )
        context = _first(
            config,
            ("context", "context_objects", "locating", "surroundings"),
            [],
        )
        orders.append(
            {
                "id": str(oid),
                "receivers": [str(x) for x in _as_id_list(allowed)],
                "required": _as_id_list(required),
                "context": _as_id_list(context),
            }
        )

    receiver_ids = [r["id"] for r in receivers]
    order_ids = [o["id"] for o in orders]
    if len(set(receiver_ids)) != len(receiver_ids):
        raise ValueError("Duplicate receiver id in the manifest")
    if len(set(order_ids)) != len(order_ids):
        raise ValueError("Duplicate order id in the manifest")
    # -- deterministic lexicographic order: order id, then receiver id
    receivers.sort(key=lambda r: r["id"])
    orders.sort(key=lambda o: o["id"])
    for order in orders:
        order["receivers"] = sorted(set(order["receivers"]))
    known_receivers = set(receiver_ids)
    for order in orders:
        unknown = [r for r in order["receivers"] if r not in known_receivers]
        if unknown:
            raise ValueError(
                "Order %s refers to unknown receiver(s): %s"
                % (order["id"], ", ".join(unknown))
            )
    return receivers, orders


_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


class _ImageIndex:
    """Index which texture images each CityObject actually uses."""

    def __init__(self, cm):
        self.cm = cm
        self.base_dir = os.path.dirname(cm.path) if cm.path else os.getcwd()
        self.textures = self._texture_table()
        self.contents = {}
        self._file_cache = {}
        self.object_images = {}
        self.object_missing = {}
        self._scan()

    def _texture_table(self):
        appearance = self.cm.j.get("appearance") or {}
        return appearance.get("textures", []) or []

    def content_id(self, path):
        key = os.path.realpath(path)
        if key in self._file_cache:
            return self._file_cache[key]
        with open(path, "rb") as handle:
            data = handle.read()
        cid = hashlib.sha256(data).hexdigest()
        self.contents[cid] = {
            "id": cid,
            "size": len(data),
            "sources": {key},
        }
        self._file_cache[key] = cid
        return cid

    def resolve(self, image):
        if not isinstance(image, str) or image == "":
            return None, "invalid_image_reference"
        if _URL_RE.match(image):
            return None, "remote_image"
        candidates = []
        if os.path.isabs(image):
            candidates.append(image)
        else:
            candidates.append(os.path.join(self.base_dir, image))
            candidates.append(os.path.abspath(image))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate, None
        return None, "not_found"

    def _record_usage(self, object_id, theme, values):
        indices = []
        _collect_texture_indices(values, indices)
        if not indices:
            return
        usage = self.object_images.setdefault(object_id, {})
        usage.setdefault(theme, set()).update(indices)

    def _scan_geometry(self, object_id, geom, theme_owner=None):
        textures = geom.get("texture") or {}
        for theme, config in textures.items():
            if isinstance(config, dict):
                self._record_usage(object_id, theme, config.get("values"))

    def _scan(self):
        templates = (self.cm.j.get("geometry-templates") or {}).get("templates", [])
        for object_id, co in self.cm.j.get("CityObjects", {}).items():
            for geom in co.get("geometry", []):
                if geom.get("type") == "GeometryInstance":
                    index = geom.get("template")
                    if isinstance(index, int) and 0 <= index < len(templates):
                        self._scan_geometry(object_id, templates[index])
                else:
                    self._scan_geometry(object_id, geom)

        for object_id, themes in self.object_images.items():
            for theme, indices in themes.items():
                for index in sorted(indices):
                    if index < 0 or index >= len(self.textures):
                        self._missing(
                            object_id,
                            theme,
                            None,
                            "texture_index_out_of_range",
                            index=index,
                        )
                        continue
                    image = self.textures[index].get("image")
                    path, reason = self.resolve(image)
                    if path is None:
                        self._missing(object_id, theme, image, reason)
                        continue
                    cid = self.content_id(path)
                    self.contents[cid]["sources"].add(os.path.realpath(path))

    def _missing(self, object_id, theme, image, reason, index=None):
        entry = {
            "object": object_id,
            "theme": theme,
            "image": image,
            "reason": reason,
        }
        if index is not None:
            entry["texture_index"] = index
        self.object_missing.setdefault(object_id, []).append(entry)

    def images_for_objects(self, object_ids):
        cids = set()
        for object_id in object_ids:
            for theme_indices in self.object_images.get(object_id, {}).values():
                for index in theme_indices:
                    if 0 <= index < len(self.textures):
                        image = self.textures[index].get("image")
                        path, _ = self.resolve(image)
                        if path is not None:
                            cids.add(self.content_id(path))
        return cids

    def missing_for_objects(self, object_ids):
        missing = []
        for object_id in object_ids:
            missing.extend(self.object_missing.get(object_id, []))
        return missing


def _collect_texture_indices(values, out):
    """Collect the texture index (element 0) of every texture coordinate list."""
    if not isinstance(values, list):
        return
    if len(values) == 0:
        return
    if isinstance(values[0], list):
        for item in values:
            _collect_texture_indices(item, out)
    else:
        if values[0] is not None:
            out.append(values[0])


class _Solver:
    """Exact assignment search with in-memory attachment accounting."""

    def __init__(self, receivers, orders, sizes, bases, contents):
        self.receivers = sorted(receivers, key=lambda r: r["id"])
        self.receiver_ids = [r["id"] for r in self.receivers]
        self.receiver_rank = {
            rid: index for index, rid in enumerate(self.receiver_ids)
        }
        self.quota = {r["id"]: r["quota"] for r in self.receivers}
        self.orders = sorted(orders, key=lambda o: o["id"])
        self.order_ids = [o["id"] for o in self.orders]
        self.domains = {}
        for order in self.orders:
            domain = [r for r in order["receivers"] if r in self.quota]
            self.domains[order["id"]] = sorted(domain)
        self.sizes = sizes
        self.bases = bases
        self.order_contents = contents
        self.cache = {}

    def _base_state(self):
        contents = {}
        loads = {}
        for rid in self.receiver_ids:
            contents[rid] = set(self.bases.get(rid, ()))
            loads[rid] = sum(self.sizes[c] for c in contents[rid])
            if loads[rid] > self.quota[rid]:
                return None, None
        return contents, loads

    def _increment(self, receiver, order_id, contents):
        current = contents[receiver]
        return sum(
            self.sizes[c] for c in self.order_contents[order_id] if c not in current
        )

    def _capacity_lower_bound(self, order_ids=None):
        """Necessary condition: even the cheapest possible attachment set must fit.

        For every content, at least one copy has to exist on some receiver that
        can take an order using it.  Content already present in a receiver base
        is free for that receiver.  Summing these unavoidable bytes and comparing
        with the summed quotas rejects obviously over-subscribed manifests before
        the combinatorial search starts.
        """
        if order_ids is None:
            order_ids = self.order_ids
        required = sum(
            sum(self.sizes[c] for c in self.bases.get(rid, ()))
            for rid in self.receiver_ids
        )
        users = {}
        for oid in order_ids:
            for cid in self.order_contents[oid]:
                users.setdefault(cid, set()).add(oid)
        for cid, order_ids in users.items():
            holders = {
                rid for rid in self.receiver_ids if cid in self.bases.get(rid, ())
            }
            domains = [set(self.domains[oid]) for oid in order_ids]
            if all(domain & holders for domain in domains):
                continue
            candidates = sorted(
                {rid for domain in domains for rid in domain} | holders
            )
            best = None
            if len(candidates) <= 14:
                for mask in range(1 << len(candidates)):
                    chosen = {
                        candidates[i]
                        for i in range(len(candidates))
                        if mask & (1 << i)
                    } | holders
                    if all(domain & chosen for domain in domains):
                        copies = len(chosen - holders)
                        if best is None or copies < best:
                            best = copies
            if best is None:
                best = 1
            required += best * self.sizes[cid]
        capacity = sum(self.quota.values())
        if required > capacity:
            return required, capacity
        return None

    def _greedy(self, mode):
        contents, loads = self._base_state()
        if contents is None:
            return None
        assignment = {}
        if mode == "id":
            order_ids = list(self.order_ids)
        elif mode == "tight":
            order_ids = sorted(
                self.order_ids,
                key=lambda oid: (
                    len(self.domains[oid]),
                    -sum(self.sizes[c] for c in self.order_contents[oid]),
                    oid,
                ),
            )
        else:
            order_ids = sorted(
                self.order_ids,
                key=lambda oid: (
                    -sum(self.sizes[c] for c in self.order_contents[oid]),
                    len(self.domains[oid]),
                    oid,
                ),
            )
        for oid in order_ids:
            best = None
            for rid in self.domains[oid]:
                increment = self._increment(rid, oid, contents)
                if loads[rid] + increment > self.quota[rid]:
                    continue
                key = (increment, self.receiver_rank[rid])
                if best is None or key < best[0]:
                    best = (key, rid, increment)
            if best is None:
                return None
            _, rid, increment = best
            assignment[oid] = rid
            contents[rid].update(self.order_contents[oid])
            loads[rid] += increment
        return assignment

    def _lower_bound(self, index, contents):
        remaining = self.order_ids[index:]
        needed = set()
        for oid in remaining:
            needed.update(self.order_contents[oid])
        if not needed:
            return 0
        # -- a content already present on a receiver is free for every order whose
        # domain includes that receiver; otherwise at least one new copy is
        # needed.  Summing the unavoidable copies is a valid (weak) bound and
        # cheap enough to evaluate at every search node.
        covered = {}
        for cid in needed:
            covered[cid] = {rid for rid in self.receiver_ids if cid in contents[rid]}
        total = 0
        for cid in needed:
            domains = [
                set(self.domains[oid])
                for oid in remaining
                if cid in self.order_contents[oid]
            ]
            existing = covered[cid]
            if all(domain & existing for domain in domains):
                continue
            candidates = set()
            for domain in domains:
                candidates.update(domain)
            candidates = sorted(candidates)
            best_copies = None
            if len(candidates) <= 12:
                for mask in range(1 << len(candidates)):
                    chosen = {
                        candidates[i]
                        for i in range(len(candidates))
                        if mask & (1 << i)
                    }
                    if all(domain & (existing | chosen) for domain in domains):
                        copies = len(chosen - existing)
                        if best_copies is None or copies < best_copies:
                            best_copies = copies
            if best_copies is None:
                # Too many receivers for an exact hitting set; one new copy is
                # still a valid lower bound.
                best_copies = 1
            total += best_copies * self.sizes[cid]
        return total

    def _search(self, index, contents, loads, total, assignment, best):
        if index == len(self.order_ids):
            if total < best["cost"]:
                best["cost"] = total
                best["assignment"] = dict(assignment)
            return
        if total >= best["cost"]:
            return
        if total + self._lower_bound(index, contents) >= best["cost"]:
            return
        state = (
            index,
            tuple(tuple(sorted(contents[rid])) for rid in self.receiver_ids),
        )
        if state in self.cache and self.cache[state] <= total:
            return
        self.cache[state] = total
        oid = self.order_ids[index]
        for rid in self.domains[oid]:
            increment = self._increment(rid, oid, contents)
            if loads[rid] + increment > self.quota[rid]:
                continue
            added = [c for c in self.order_contents[oid] if c not in contents[rid]]
            contents[rid].update(added)
            loads[rid] += increment
            assignment[oid] = rid
            self._search(
                index + 1,
                contents,
                loads,
                total + increment,
                assignment,
                best,
            )
            del assignment[oid]
            loads[rid] -= increment
            contents[rid].difference_update(added)

    def _search_lexicographic(self, index, contents, loads, total, target, assignment):
        if index == len(self.order_ids):
            return dict(assignment) if total == target else None
        if total > target:
            return None
        if total + self._lower_bound(index, contents) > target:
            return None
        state = (
            index,
            tuple(tuple(sorted(contents[rid])) for rid in self.receiver_ids),
        )
        if state in self.failed:
            return None
        oid = self.order_ids[index]
        for rid in self.domains[oid]:
            increment = self._increment(rid, oid, contents)
            if loads[rid] + increment > self.quota[rid]:
                continue
            added = [c for c in self.order_contents[oid] if c not in contents[rid]]
            contents[rid].update(added)
            loads[rid] += increment
            assignment[oid] = rid
            found = self._search_lexicographic(
                index + 1,
                contents,
                loads,
                total + increment,
                target,
                assignment,
            )
            if found is not None:
                return found
            del assignment[oid]
            loads[rid] -= increment
            contents[rid].difference_update(added)
        self.failed.add(state)
        return None

    def solve(self):
        if self._capacity_lower_bound() is not None:
            return None
        best = {"cost": float("inf"), "assignment": None}
        for mode in ("id", "tight", "large"):
            greedy = self._greedy(mode)
            if greedy is None:
                continue
            contents, loads = self._base_state()
            total = sum(loads.values())
            for oid in self.order_ids:
                rid = greedy[oid]
                total += self._increment(rid, oid, contents)
                contents[rid].update(self.order_contents[oid])
            if total < best["cost"]:
                best["cost"] = total
                best["assignment"] = greedy
        if best["assignment"] is None:
            if not self.feasible(self.order_ids):
                return None
        contents, loads = self._base_state()
        if contents is None:
            return None
        self._search(0, contents, loads, sum(loads.values()), {}, best)
        optimal = int(best["cost"])
        contents, loads = self._base_state()
        self.failed = set()
        assignment = self._search_lexicographic(
            0, contents, loads, sum(loads.values()), optimal, {}
        )
        if assignment is None:
            # The greedy start already proves feasibility, so this can only be
            # reached if the branch-and-bound pruned too aggressively.
            assignment = best["assignment"]
        return assignment, optimal

    def feasible(self, order_ids):
        """Return True when the given orders can all be placed within quota."""
        if self._base_state()[0] is None:
            return False
        order_ids = sorted(order_ids, key=self.order_ids.index)
        contents, loads = self._base_state()
        if contents is None:
            return False
        seen = set()

        def visit(index):
            if index == len(order_ids):
                return True
            state = (index, tuple(tuple(sorted(contents[r])) for r in self.receiver_ids))
            if state in seen:
                return False
            oid = order_ids[index]
            for rid in self.domains[oid]:
                increment = self._increment(rid, oid, contents)
                if loads[rid] + increment > self.quota[rid]:
                    continue
                added = [c for c in self.order_contents[oid] if c not in contents[rid]]
                contents[rid].update(added)
                loads[rid] += increment
                if visit(index + 1):
                    return True
                loads[rid] -= increment
                contents[rid].difference_update(added)
            seen.add(state)
            return False

        return visit(0)


def _minimal_infeasible_orders(solver, time_budget=2.0):
    import time

    deadline = time.monotonic() + time_budget
    core = list(solver.order_ids)
    changed = True
    while changed:
        changed = False
        for oid in list(core):
            trial = [x for x in core if x != oid]
            if solver._capacity_lower_bound(trial) is not None:
                core = trial
                changed = True
                break
            if time.monotonic() > deadline:
                return core
            if not solver.feasible(trial):
                core = trial
                changed = True
                break
    return core


def _content_name(content):
    sources = sorted(content["sources"])
    names = sorted(os.path.basename(path) for path in sources)
    return names[0] if names else "texture"


def _package_filenames(contents):
    """Give every distinct content a deterministic, collision-free filename."""
    names = {}
    by_base = {}
    for cid, content in contents.items():
        base = _content_name(content)
        by_base.setdefault(base.casefold(), []).append((cid, base))
    for group in by_base.values():
        group.sort(key=lambda item: item[0])
        if len(group) == 1:
            cid, base = group[0]
            names[cid] = base
        else:
            for cid, base in group:
                stem, extension = os.path.splitext(base)
                names[cid] = "%s-%s%s" % (stem, cid[:8], extension)
    return names


def _is_within(path, directory):
    path = os.path.realpath(path)
    directory = os.path.realpath(directory)
    return path == directory or path.startswith(directory + os.sep)


def _build_report(
    status,
    receivers,
    orders,
    solver,
    index,
    assignment=None,
    cost=None,
    reason=None,
):
    report = {
        "status": status,
        "receivers": [],
        "orders": [],
        "total_attachment_bytes": cost,
    }
    if reason is not None:
        report["reason"] = reason
    for receiver in receivers:
        rid = receiver["id"]
        base_contents = set(solver.bases.get(rid, ()))
        report["receivers"].append(
            {
                "id": rid,
                "quota": receiver["quota"],
                "quota_bytes": receiver["quota"],
                "base": list(receiver["base"]),
                "base_attachment_bytes": sum(
                    solver.sizes[c] for c in base_contents
                ),
            }
        )
    for order in orders:
        entry = {
            "id": order["id"],
            "receivers": list(order["receivers"]),
            "required": list(order["required"]),
            "context": list(order["context"]),
            "attachment_bytes": sum(
                solver.sizes[c] for c in solver.order_contents[order["id"]]
            ),
        }
        if assignment is not None:
            entry["receiver"] = assignment.get(order["id"])
        report["orders"].append(entry)

    missing = []
    seen = set()
    for entry in index.object_missing.values():
        for item in entry:
            key = (
                item.get("object"),
                item.get("theme"),
                item.get("image"),
                item.get("reason"),
                item.get("texture_index"),
            )
            if key not in seen:
                seen.add(key)
                missing.append(item)
    report["missing_images"] = sorted(
        missing,
        key=lambda m: (
            str(m.get("object")),
            str(m.get("theme")),
            str(m.get("image")),
        ),
    )
    return report


def plan_dispatch(cm, manifest):
    """Compute an optimal dispatch plan without writing any package."""
    receivers, orders = normalize_manifest(manifest)
    index = _ImageIndex(cm)
    known_objects = set(cm.j.get("CityObjects", {}))

    unknown_objects = []
    for receiver in receivers:
        for object_id in receiver["base"]:
            if object_id not in known_objects:
                unknown_objects.append((receiver["id"], object_id))
    for order in orders:
        for object_id in order["required"] + order["context"]:
            if object_id not in known_objects:
                unknown_objects.append((order["id"], object_id))

    base_contents = {}
    usable_receivers = []
    base_missing = {}
    for receiver in receivers:
        rid = receiver["id"]
        missing = index.missing_for_objects(receiver["base"])
        base_missing[rid] = missing
        cids = index.images_for_objects(receiver["base"])
        base_contents[rid] = frozenset(cids)
        if not missing:
            usable_receivers.append(receiver)

    order_contents = {}
    order_missing = {}
    for order in orders:
        objects = order["required"] + order["context"]
        order_missing[order["id"]] = index.missing_for_objects(objects)
        order_contents[order["id"]] = frozenset(index.images_for_objects(objects))

    sizes = {cid: content["size"] for cid, content in index.contents.items()}
    solver = _Solver(usable_receivers, orders, sizes, base_contents, order_contents)

    def missing_by_object():
        by_object = {}
        for item in _dedupe_missing(base_missing, order_missing):
            object_id = item.get("object")
            by_object.setdefault(object_id, []).append(
                {"theme": item.get("theme"), "image": item.get("image"), "reason": item.get("reason")}
            )
        return [
            {"object": object_id, "themes": sorted(
                {entry["theme"] for entry in entries if entry["theme"] is not None}
            ), "missing": entries}
            for object_id, entries in sorted(by_object.items(), key=lambda x: str(x[0]))
        ]

    def infeasible(reason):
        report = _build_report(
            "infeasible",
            receivers,
            orders,
            solver,
            index,
            reason=reason,
        )
        report["missing_images"] = sorted(
            _dedupe_missing(base_missing, order_missing),
            key=lambda m: (
                str(m.get("object")),
                str(m.get("theme")),
                str(m.get("image")),
            ),
        )
        report["missing_objects"] = missing_by_object()
        if unknown_objects:
            report["unknown_objects"] = [
                {"owner": owner, "object": object_id}
                for owner, object_id in unknown_objects
            ]
        return report

    missing_any = any(order_missing.values()) or any(base_missing.values())
    unsendable = [
        oid for oid in solver.order_ids if len(solver.domains[oid]) == 0
    ]
    solved = None if (missing_any or unsendable) else solver.solve()
    quota_blocked = solved is None and not missing_any and not unsendable
    if solved is None:
        reasons = []
        if unknown_objects:
            reasons.append("unknown_objects")
        if missing_any:
            reasons.append("missing_images")
        if unsendable:
            reasons.append("no_allowed_receiver")
        if quota_blocked:
            reasons.append("quota")
        elif missing_any or unsendable:
            # -- an order that cannot be built at all is itself the blocker,
            # even if some remaining orders would also not fit.
            if not missing_any and solver._capacity_lower_bound() is not None:
                reasons.append("quota")
        reason = reasons[0] if len(reasons) == 1 else "multiple"
        report = infeasible(reason)
        report["reasons"] = reasons
        core = _minimal_infeasible_orders(solver) if not unsendable else unsendable
        blocking_receivers = sorted(
            {
                rid
                for oid in core
                for rid in solver.domains.get(oid, [])
            }
        )
        report["blocking_orders"] = core
        report["blocking_receivers"] = blocking_receivers
        parts = []
        if missing_any:
            parts.append("some required images are missing")
        if unsendable:
            parts.append(
                "orders %s have no allowed receiver" % ", ".join(unsendable)
            )
        if "quota" in reasons:
            parts.append(
                "orders %s do not fit the attachment quotas of receiver(s) %s"
                % (", ".join(core), ", ".join(blocking_receivers))
            )
        report["detail"] = "No deliverable dispatch: " + "; ".join(parts) + "."
        return report

    assignment, cost = solved
    report = _build_report(
        "ok",
        receivers,
        orders,
        solver,
        index,
        assignment=assignment,
        cost=cost,
    )
    report["missing_objects"] = []
    packages = {}
    for rid in sorted(set(assignment.values())):
        assigned_orders = sorted(
            oid for oid, receiver in assignment.items() if receiver == rid
        )
        objects = set()
        receiver = next(r for r in receivers if r["id"] == rid)
        objects.update(receiver["base"])
        for oid in assigned_orders:
            order = next(o for o in orders if o["id"] == oid)
            objects.update(order["required"])
            objects.update(order["context"])
        cids = set(base_contents.get(rid, ()))
        for oid in assigned_orders:
            cids.update(order_contents[oid])
        packages[rid] = {
            "receiver": rid,
            "orders": assigned_orders,
            "base": list(receiver["base"]),
            "objects": sorted(objects),
            "quota": receiver["quota"],
            "quota_bytes": receiver["quota"],
            "attachment_bytes": sum(sizes[c] for c in cids),
            "attachments": [
                {
                    "content": cid,
                    "bytes": sizes[cid],
                    "sources": sorted(index.contents[cid]["sources"]),
                }
                for cid in sorted(cids, key=lambda c: (_content_name(index.contents[c]), c))
            ],
            "missing_images": [],
            "unresolved_objects": [],
            # -- where each order may go, useful when reading the plan
            "choices": {
                oid: list(solver.domains[oid]) for oid in assigned_orders
            },
        }
    report["packages"] = packages
    return report


def _dedupe_missing(*groups):
    result = []
    seen = set()
    for group in groups:
        if isinstance(group, dict):
            iterable = []
            for items in group.values():
                iterable.extend(items)
        else:
            iterable = group
        for item in iterable:
            key = (
                item.get("object"),
                item.get("theme"),
                item.get("image"),
                item.get("reason"),
                item.get("texture_index"),
            )
            if key not in seen:
                seen.add(key)
                result.append(item)
    return result


def _resolve_for_entry(index, image):
    path, _ = index.resolve(image)
    if path is None:
        return None
    return index.content_id(path)


def write_packages(cm, plan, output_dir):
    """Write only the final, independent packages described by *plan*."""
    if plan.get("status") != "ok":
        raise ValueError("Cannot write packages for a non-deliverable plan")
    output_dir = os.path.abspath(output_dir)
    source_dir = os.path.dirname(os.path.abspath(cm.path)) if cm.path else None
    if source_dir and _is_within(output_dir, source_dir):
        raise ValueError(
            "Refusing to write packages inside the source model directory (%s); "
            "choose a separate output directory" % source_dir
        )
    staging_root = output_dir + ".tmp-write"
    if os.path.isdir(staging_root):
        shutil.rmtree(staging_root)
    os.makedirs(staging_root)
    index = _ImageIndex(cm)
    written = []
    for rid, package in sorted(plan.get("packages", {}).items()):
        receiver_dir = os.path.join(staging_root, rid)
        appearances_dir = os.path.join(receiver_dir, "appearances")
        os.makedirs(appearances_dir)

        subset = cm.get_subset_ids_exact(package["objects"])
        if (subset.j.get("appearance") or {}).get("textures"):
            _merge_equal_textures(cm, subset, index, None)
        _sync_instances(cm, subset)
        cids = set()
        for texture in (subset.j.get("appearance") or {}).get("textures", []):
            cid = _resolve_for_entry(index, texture.get("image"))
            if cid is None:
                raise IOError(
                    "Texture image disappeared while writing package %s: %s"
                    % (rid, texture.get("image"))
                )
            cids.add(cid)
        contents = {cid: index.contents[cid] for cid in cids}
        filenames = _package_filenames(contents)
        for texture in (subset.j.get("appearance") or {}).get("textures", []):
            cid = _resolve_for_entry(index, texture.get("image"))
            texture["image"] = posixpath.join("appearances", filenames[cid])

        for cid in sorted(cids, key=lambda c: filenames[c]):
            source = sorted(index.contents[cid]["sources"])[0]
            shutil.copyfile(source, os.path.join(appearances_dir, filenames[cid]))

        cityjson_name = "%s.city.json" % _safe_filename(rid)
        cityjson_path = os.path.join(receiver_dir, cityjson_name)
        _validate_package_payload(subset)
        payload = json.dumps(subset.j, separators=(",", ":"))
        with open(cityjson_path, "w", encoding="utf-8") as handle:
            handle.write(payload)

        manifest = {
            "receiver": rid,
            "orders": package["orders"],
            "base": package["base"],
            "objects": package["objects"],
            "cityjson": cityjson_name,
            "cityjson_bytes": os.path.getsize(cityjson_path),
            "attachment_quota": plan["packages"][rid].get("quota"),
            "attachment_bytes": sum(
                index.contents[cid]["size"] for cid in cids
            ),
            "attachments": [
                {
                    "path": posixpath.join("appearances", filenames[cid]),
                    "bytes": index.contents[cid]["size"],
                    "content": cid,
                    "sources": sorted(index.contents[cid]["sources"]),
                }
                for cid in sorted(cids, key=lambda c: filenames[c])
            ],
        }
        with open(os.path.join(receiver_dir, "package.json"), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)
    # -- publish the whole set at once; a receiver never sees a partial package
    if os.path.isdir(output_dir):
        shutil.rmtree(output_dir)
    os.replace(staging_root, output_dir)
    for rid in sorted(plan.get("packages", {})):
        written.append(os.path.join(output_dir, rid))
    return written


def _merge_equal_textures(cm, subset, index, texture_entries):
    """Merge Texture Objects that carry byte-identical images in a package.

    The source model can refer to the same bytes through two different files (or
    the same file twice).  On a receiver that is still one image, so the package
    has one attachment and one Texture Object per distinct content.
    """
    from cjio import subset as subset_module

    resolved = {}
    for entry in subset.j.get("appearance", {}).get("textures", []):
        cid = _resolve_for_entry(index, entry.get("image"))
        resolved[id(entry)] = cid
    subset_module.dedupe_texture_references(
        subset.j,
        merge=lambda left, right: resolved.get(id(left)) is not None
        and resolved.get(id(left)) == resolved.get(id(right)),
    )


def _sync_instances(source, subset):
    """Keep each GeometryInstance's anchor vertex valid in the package."""
    subset_vertices = subset.j.setdefault("vertices", [])
    for co in subset.j.get("CityObjects", {}).values():
        for geom in co.get("geometry", []):
            if geom.get("type") != "GeometryInstance":
                continue
            anchors = []
            for anchor in geom.get("boundaries", []):
                if isinstance(anchor, int) and 0 <= anchor < len(subset_vertices):
                    if anchor not in anchors:
                        anchors.append(anchor)
            if anchors:
                geom["boundaries"] = anchors


def _validate_package_payload(package):
    """Fail fast when a package still points outside itself."""
    j = package.j
    objects = j["CityObjects"]
    for object_id, co in objects.items():
        for relation in ("parents", "children", "members"):
            for other in co.get(relation, []):
                if other not in objects:
                    raise ValueError(
                        "Package of %s has a dangling %s reference %s -> %s"
                        % (j.get("metadata", {}).get("identifier", "?"), relation, object_id, other)
                    )
    textures = (j.get("appearance") or {}).get("textures", [])
    for geom in _iter_package_geometries(j):
        for theme in (geom.get("texture") or {}).values():
            values = theme.get("values") if isinstance(theme, dict) else None
            if values is None:
                continue
            indices = []
            _collect_texture_indices(values, indices)
            for index in indices:
                if index >= len(textures):
                    raise ValueError(
                        "Texture index %d out of range in package" % index
                    )


def _iter_package_geometries(j):
    for co in j.get("CityObjects", {}).values():
        for geom in co.get("geometry", []):
            yield geom
    for geom in (j.get("geometry-templates") or {}).get("templates", []):
        yield geom


def _safe_filename(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "package"


def run(cm, manifest, output_dir):
    """Plan, report, and (when deliverable) write the final packages."""
    plan = plan_dispatch(cm, manifest)
    if plan.get("status") == "ok":
        write_packages(cm, plan, output_dir)
    return plan
