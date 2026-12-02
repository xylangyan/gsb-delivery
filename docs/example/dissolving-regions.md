# Dissolving polygons into regions

A Topology can merge polygons that belong together and share a border, for
example parcels of the same land use that become one patrol region, without
recomputing the geometry. `dissolve` works on the arcs of the existing topology:
the polygons never overlap, so an arc is used by two rings at most.

1. [Regions and patrol borders](#regions-and-patrol-borders)
2. [What is kept](#what-is-kept)

* * *

## Regions and patrol borders

Polygons are grouped by a geometry id (the default) or by a property. Polygons of
the same group that share an arc become one face; polygons that only touch at a
point stay separate faces. The result keeps the original object and adds two
objects: the regions and the patrol borders between them.

!!! example

    A 3 by 3 grid of unit parcels: the center parcel is `乙`, the other eight are
    `甲`, and a detached `甲` square northeast of the grid touches it only at a
    corner. Every unit edge is one original arc. `parcels` is the TopoJSON
    topology of those parcels, read from a file or already built.

    ```python
    import topojson as tp

    topo = tp.Topology(parcels, object_name="parcels")
    dissolved = topo.dissolve(key="use")
    dissolved.output["objects"].keys()
    ```
    ```text
    dict_keys(['parcels', 'regions', 'patrols'])
    ```

    The eight connected `甲` parcels merge into one face with a unit hole where
    `乙` is, and the detached square stays a second face without a hole:

    ```python
    jia = dissolved.output["objects"]["regions"]["geometries"][0]
    jia["type"], len(jia["arcs"]), len(jia["arcs"][0])
    ```
    ```text
    ('MultiPolygon', 2, 2)
    ```

    The patrol object lists one line per region pair, and one entry per shared
    arc with its length and the signed reference of each side:

    ```python
    patrol = dissolved.output["objects"]["patrols"]["geometries"][0]
    patrol["properties"]["groups"], len(patrol["properties"]["borders"])
    ```
    ```text
    (['甲', '乙'], 4)
    ```

    The two sides walk each border arc in opposite directions:

    ```python
    patrol["properties"]["borders"][0]
    ```
    ```text
    {'arc': 5, 'references': [5, -6], 'length': 1.0}
    ```

* * *

## What is kept

- The original arcs, transform and bbox are passed on unchanged; arc indices are
  never renumbered, so outer boundaries and hole boundaries keep their original
  arc references, including their direction.
- An arc shared by two groups stays on the boundary of both regions and is
  reported in the patrol object. An arc shared by two rings of the same group is
  an internal seam and disappears from the regions, though it stays in the
  topology.
- Polygons that meet at a point only do not share an arc: they are not merged and
  the point is not listed as a border.
- The input object stays in the topology and can be read on its own. The output
  is a standard TopoJSON topology, so any TopoJSON reader can open it.
- With a transform, the border length is computed in world coordinates; the arc
  references stay the same, so a topology with a different x and y scale reports
  different lengths for the same arc ids.
