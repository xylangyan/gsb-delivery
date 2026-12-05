# Pyvisgraph - Python Visibility Graph

[![MIT License](https://img.shields.io/github/license/taipanrex/pyvisgraph.svg?style=flat)](/LICENSE.txt)
[![PyPI](https://img.shields.io/pypi/v/pyvisgraph.svg?style=flat)](https://pypi.python.org/pypi/pyvisgraph)

Given a set of simple obstacle polygons, build a visibility graph and find
the shortest path between two points.

![Figure 1](docs/images/graph.png)

Pyvisgraph is a MIT-licensed Python package for building visibility graphs from
a list of simple obstacle polygons. The visibility graph algorithm (D.T. Lee)
runs in O(n^2 log n) time. The shortest path is found using Djikstra's
algorithm.

To see how visibility graphs work interactively, take a look at the
[Visibility Graph Simulator](https://github.com/TaipanRex/visgraph_simulator)
built with Pyvisgraph.

## Installing Pyvisgraph
```
$ pip install pyvisgraph
```
Pyvisgraph supports Python 2 and 3.

## Usage
Here is an example of building a visibility graph given a list of
simple polygons:
```
>>> import pyvisgraph as vg
>>> polys = [[vg.Point(0.0,1.0), vg.Point(3.0,1.0), vg.Point(1.5,4.0)],
>>>          [vg.Point(4.0,4.0), vg.Point(7.0,4.0), vg.Point(5.5,8.0)]]
>>> g = vg.VisGraph()
>>> g.build(polys)
>>> shortest = g.shortest_path(vg.Point(1.5,0.0), vg.Point(4.0, 6.0))
>>> print shortest
[Point(1.50, 0.00), Point(3.00, 1.00), Point(4.00, 6.00)]
```
Once the visibility graph is built, it can be saved and subsequently loaded.
This is useful for large graphs where build time is long. `pickle` is used
for saving and loading.
```
>>> g.save('graph.pk1')
>>> g2 = VisGraph()
>>> g2.load('graph.pk1')
```
For obstacles with a large number of points, Pyvisgraph can take advantage of
processors with multiple cores using the `multiprocessing` module. Simply
add the number of workers (processes) to the `build` method:
```
>>> g.build(polys, workers=4)
```
Pyvisgraph also has some useful helper functions:
* `g.update([list of Points])`: Updates the visibility graph
  by checking visibility of each `Point` in the list.
* `g.point_in_polygon(Point)`: Check if `Point` is in the interior of any of
  the obstacle polygons. Returns the polygon_id of said polygon, -1 if not
  inside any polygon.
* `g.closest_point(Point, polygon_id)`: Return the closest point outside
  polygon with polygon_id from Point.

For further examples, please look at the scripts provided in the `examples`
folder.

## Original-map slope occlusion sign-off

`pyvisgraph.occlusion` adds an additive, archival verification of angular
occlusion for survey rays. The visibility graph and shortest-path queries are
unchanged; this module only signs off which original contour/edge a ray
first meets inside an approved slope window.

With the station at the origin, every ray in the positive-x half-plane is
`R_m(t) = (t, m*t)` and is identified by the exact rational slope `m`. The
table is built from the actual turning directions of the original vertices
(event sweep), never by iterating decimal slopes. All intersection math uses
`fractions.Fraction`, so corners and edge-collinear directions are decided
exactly: a corner contact cites both incident original edges, and a ray
running along an original edge counts the nearer endpoint as the first
contact.

```
>>> import pyvisgraph as vg
>>> from pyvisgraph.occlusion import build_occlusion_table
>>> A = [vg.Point(2,0), vg.Point(3,0), vg.Point(3,1), vg.Point(2,1)]   # [2,3] x [0,1]
>>> B = [vg.Point(4,-1), vg.Point(5,-1), vg.Point(5,3), vg.Point(4,3)] # [4,5] x [-1,3]
>>> table = build_occlusion_table([A, B], slope_window=(-1, 1),
...                               contour_names=["A", "B"])
>>> for r in table.ranges:
...     print(r.slope_notation(), r.status, r.contour_name, r.edge_label)
[-1, -1/4) clear None None
[-1/4, 0) occluded B B.left#3
[0, 1/2] occluded A A.left#3
(1/2, 3/4] occluded B B.left#3
(3/4, 1] clear None None
```

At `m=1/2` the ray first passes A's top-left corner `(2, 1)`, so
`table.first_at("1/2")` returns evidence for both `A.top#2` and `A.left#3`;
the same ray later enters B (`B.left#3` at `(4, 2)`), which remains
inspectable in the full contact chain. Removing A from the other approved
map version (`examples/data/survey_small_map.json`, version
`approved_without_A`) makes all of B's closed interval `[-1/4, 3/4]`
certifiable, while the original table is independently re-checked.

Useful entry points: `OcclusionSignoff(polygons, origin=..., slope_window=...)`
(also aliased `OcclusionTable`), `build_occlusion_table`,
`ray_first_contact`, `table.verdict_at(m)`, `table.ranges`,
`table.events` (exact open/closed boundary checks), `table.edge_changes`
(including same-contour edge switches at corners), `table.render_text()`
and `table.to_json()`. The runnable self-checking demo is
`examples/4_occlusion_signoff.py` and the acceptance tests are in
`tests/test_occlusion_signoff.py`.

## Example & performance
This example uses a shapefile representing world shorelines as obstacles.
Two vessels were picked randomly and their current location found
using [AIS](https://en.wikipedia.org/wiki/Automatic_identification_system). Red
lines are laden voyage legs (carrying cargo) and dotted blue lines are ballast
legs (no cargo, moving to load destination). Pyvisgraph has the following
performance on a Microsoft Surface Pro 3 (Intel i7-4650U @ 1.7Ghz, 8GB DDR3
RAM), where time is in seconds:
```
Shoreline obstacle graph [points: 4335 edges: 4335]
Using 4 worker processes...
Time to create visibility graph: 554.683238029
Visibility graph edges: 118532
Time to update visgraph & find shortest path: 1.09287905693
Shorest path nodes: 19
Time to find shortest path between existing points: 0.508340835571
```
For one vessel the origin and destination Points were not part of the built
visibility graph and had to first be computed. For the second vessel, these
Points were first added to the visibility graph using `update`, then finding
the shortest path is faster. Using Matplotlib basemap to visualize the routes:
![Figure 2](docs/images/example.png)

For more information about the implementation, see these series of articles:
* [Distance Tables Part 1: Defining the Problem](https://taipanrex.github.io/2016/09/17/Distance-Tables-Part-1-Defining-the-Problem.html)
* [Distance Tables Part 2: Lee's Visibility Graph Algorithm](https://taipanrex.github.io/2016/10/19/Distance-Tables-Part-2-Lees-Visibility-Graph-Algorithm.html)
* More to come...
