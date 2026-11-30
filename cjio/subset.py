"""CityModel subset functions"""

import copy


def select_co_ids(j, IDs):
    IDs = list(IDs)
    re = set()
    for theid in IDs:
        if theid in j["CityObjects"] and "parents" not in j["CityObjects"][theid]:
            re.add(theid)

    # deal with CityObjectGroup
    for each in j["CityObjects"]:
        if each in IDs:
            if (
                j["CityObjects"][each]["type"] == "CityObjectGroup"
                and "members" in j["CityObjects"][each]
            ):
                for member in j["CityObjects"][each]["members"]:
                    re.add(member)

    # -- add children "recursively"
    children_list = []
    for id in re:
        if "children" in j["CityObjects"][id]:
            for child in j["CityObjects"][id]["children"]:
                children_list.append(child)
    while len(children_list) > 0:
        c = children_list.pop()
        re.add(c)
        if "children" in j["CityObjects"][c]:
            for child in j["CityObjects"][c]["children"]:
                children_list.append(child)
    return re


def process_geometry(j, j2):
    # -- update vertex indices
    oldnewids = {}
    newvertices = []
    for each in j2["CityObjects"]:
        if "geometry" in j2["CityObjects"][each]:
            for geom in j2["CityObjects"][each]["geometry"]:
                if geom["type"] == "GeometryInstance":
                    # -- boundaries are indices into 'vertices' that anchor the
                    # instance; keep them resolvable without renumbering below
                    for index, anchor in enumerate(geom.get("boundaries", [])):
                        if isinstance(anchor, int) and 0 <= anchor < len(j["vertices"]):
                            geom["boundaries"][index] = _keep_vertex(
                                j["vertices"][anchor], oldnewids, newvertices
                            )
                    continue
                update_array_indices(
                    geom["boundaries"], oldnewids, j["vertices"], newvertices, -1
                )
    j2["vertices"] = newvertices


def _keep_vertex(vertex, oldnewids, newvertices):
    key = (vertex[0], vertex[1], vertex[2])
    if key in oldnewids:
        return oldnewids[key]
    oldnewids[key] = len(newvertices)
    newvertices.append(list(vertex))
    return oldnewids[key]


def process_templates(j, j2):
    dOldNewIDs = {}
    newones = []
    for each in j2["CityObjects"]:
        if "geometry" in j2["CityObjects"][each]:
            for geom in j2["CityObjects"][each]["geometry"]:
                if geom["type"] == "GeometryInstance":
                    if "geometry-templates" not in j:
                        raise ValueError(
                            "CityObject %s is a GeometryInstance, but the model has "
                            "no geometry-templates" % each
                        )
                    t = geom["template"]
                    if t < 0 or t >= len(j["geometry-templates"]["templates"]):
                        raise ValueError(
                            "CityObject %s refers to template %d, but only %d "
                            "templates exist"
                            % (each, t, len(j["geometry-templates"]["templates"]))
                        )
                    if t in dOldNewIDs:
                        geom["template"] = dOldNewIDs[t]
                    else:
                        geom["template"] = len(newones)
                        dOldNewIDs[t] = len(newones)
                        newones.append(
                            copy.deepcopy(j["geometry-templates"]["templates"][t])
                        )
    if len(newones) > 0:
        j2["geometry-templates"] = {}
        j2["geometry-templates"]["vertices-templates"] = copy.deepcopy(
            j["geometry-templates"]["vertices-templates"]
        )
        j2["geometry-templates"]["templates"] = newones


def iter_geometries(j):
    """Yield every geometry that can carry material/texture references.

    This includes the geometries of the CityObjects and the geometries of the
    geometry templates.  Geometry templates are not CityObjects, but their
    material and texture indices point into the same appearance tables.
    """
    for each in j["CityObjects"]:
        for geom in j["CityObjects"][each].get("geometry", []):
            yield geom
    for geom in j.get("geometry-templates", {}).get("templates", []):
        yield geom


def process_appearance(j, j2):
    # -- materials
    dOldNewIDs = {}
    newmats = []
    for geom in iter_geometries(j2):
        if "material" in geom:
            for theme in geom["material"]:
                if "value" in geom["material"][theme]:
                    v = geom["material"][theme]["value"]
                    if v in dOldNewIDs:
                        geom["material"][theme]["value"] = dOldNewIDs[v]
                    else:
                        geom["material"][theme]["value"] = len(newmats)
                        dOldNewIDs[v] = len(newmats)
                        newmats.append(copy.deepcopy(j["appearance"]["materials"][v]))
                if "values" in geom["material"][theme]:
                    update_array_indices(
                        geom["material"][theme]["values"],
                        dOldNewIDs,
                        j["appearance"]["materials"],
                        newmats,
                        -1,
                    )
    if len(newmats) > 0:
        j2["appearance"]["materials"] = newmats

    # -- textures references (first int in the arrays)
    dOldNewIDs = {}
    newtextures = []
    for geom in iter_geometries(j2):
        if "texture" in geom:
            for theme in geom["texture"]:
                if "values" in geom["texture"][theme]:
                    update_array_indices(
                        geom["texture"][theme]["values"],
                        dOldNewIDs,
                        j["appearance"]["textures"],
                        newtextures,
                        0,
                    )
    if len(newtextures) > 0:
        j2["appearance"]["textures"] = newtextures
    # -- textures vertices references (1+ int in the arrays)
    dOldNewIDs = {}
    newtextures = []
    for geom in iter_geometries(j2):
        if "texture" in geom:
            for theme in geom["texture"]:
                if "values" in geom["texture"][theme]:
                    update_array_indices(
                        geom["texture"][theme]["values"],
                        dOldNewIDs,
                        j["appearance"]["vertices-texture"],
                        newtextures,
                        1,
                    )
    if len(newtextures) > 0:
        j2["appearance"]["vertices-texture"] = newtextures

    # -- keep the model's default themes, they are part of the appearance
    if "default-theme-texture" in j["appearance"] and "textures" in j2["appearance"]:
        j2["appearance"]["default-theme-texture"] = j["appearance"][
            "default-theme-texture"
        ]
    if "default-theme-material" in j["appearance"] and "materials" in j2["appearance"]:
        j2["appearance"]["default-theme-material"] = j["appearance"][
            "default-theme-material"
        ]

    # -- drop appearance tables that ended up empty, but keep the default themes
    for table in ("materials", "textures", "vertices-texture"):
        if table in j2["appearance"] and len(j2["appearance"][table]) == 0:
            del j2["appearance"][table]
    if "textures" not in j2["appearance"]:
        j2["appearance"].pop("default-theme-texture", None)
    if "materials" not in j2["appearance"]:
        j2["appearance"].pop("default-theme-material", None)
    if len(j2["appearance"]) == 0:
        del j2["appearance"]


def prune_relationships(j):
    """Keep only relations whose two endpoints are present in ``j``.

    A subset can contain a child without its parent, a parent without all of its
    children, or a CityObjectGroup without all of its members.  Leaving those
    dangling references behind makes the subset invalid (and, for an offline
    package, points at objects that were deliberately not shipped).
    """
    present = set(j["CityObjects"])
    for co in j["CityObjects"].values():
        for relation in ("parents", "children", "members"):
            if relation not in co:
                continue
            kept = [other for other in co[relation] if other in present]
            if len(kept) == len(co[relation]):
                continue
            if len(kept) == 0:
                del co[relation]
            else:
                co[relation] = kept


def dedupe_texture_references(j, merge=None):
    """Merge texture entries that point at the same image.

    A CityJSON subset is allowed to repeat a Texture Object, but repeating the
    same image makes an offline package look larger than it is and obscures which
    image a face actually uses.  ``merge`` decides whether two Texture Objects
    are interchangeable; by default the image path is used.
    """
    appearance = j.get("appearance")
    if not appearance or "textures" not in appearance:
        return
    textures = appearance["textures"]
    if len(textures) < 2:
        return
    if merge is None:
        def merge(left, right):
            return left.get("image") == right.get("image")

    # -- keep the first occurrence of each texture object
    first = []
    remap = []
    kept = []
    for index, texture in enumerate(textures):
        match = None
        for other_index, other in enumerate(kept):
            if merge(other, texture):
                match = other_index
                break
        if match is not None:
            remap.append(match)
        else:
            remap.append(len(kept))
            kept.append(texture)
    if len(kept) == len(textures):
        return

    def remap_values(node):
        if not isinstance(node, list):
            return
        if len(node) == 0:
            return
        if isinstance(node[0], list):
            for item in node:
                remap_values(item)
        elif node[0] is not None:
            node[0] = remap[node[0]]

    for geom in iter_geometries(j):
        for theme in (geom.get("texture") or {}).values():
            if isinstance(theme, dict) and "values" in theme:
                remap_values(theme["values"])
    appearance["textures"] = kept


def update_array_indices(a, dOldNewIDs, oldarray, newarray, slicearray):
    # -- slicearray: -1=none ; 0=use-only-first (for textures) ; 1=use-1+ (for textures)
    # -- a must be an array
    # -- issue with passing integer is that it's non-mutable, thus can't update
    # -- (or I don't know how...)
    for i, each in enumerate(a):
        if isinstance(each, list):
            update_array_indices(each, dOldNewIDs, oldarray, newarray, slicearray)
        elif each is not None:
            if (
                (slicearray == -1)
                or (slicearray == 0 and i == 0)
                or (slicearray == 1 and i > 0)
            ):
                if each in dOldNewIDs:
                    a[i] = dOldNewIDs[each]
                else:
                    a[i] = len(newarray)
                    dOldNewIDs[each] = len(newarray)
                    newarray.append(copy.deepcopy(oldarray[each]))
