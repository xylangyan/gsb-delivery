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

## Time-aware dispatch

`pyvisgraph.dispatch` adds approved-corridor dispatch on top of the static
visibility graph.  The static graph still answers only "what is geometrically
visible"; dispatch answers "what may be issued, with which door ticket, and
when does the vehicle arrive".

```python
from pyvisgraph import Point
from pyvisgraph.dispatch import Corridor, Dispatcher, Door, MapVersion, WorkOrder

version = MapVersion("v1", [[Point(3, 1), Point(3, 2),
                             Point(4, 2), Point(4, 1)]])
version.add_door(Door("D1", Point(2, 0), Point(4, 0)),
                 window=(100, 104))
version.add_corridor(Corridor(
    "straight",
    [Point(0, 0), Point(2, 0), Point(4, 0), Point(5, 0), Point(7, 0)],
    durations=[2, 2, 1, 2], door_legs={1: "D1"}))
version.add_corridor(Corridor(
    "detour",
    [Point(0, 0), Point(2, -1), Point(5, 0), Point(7, 0)],
    durations=[3, 4, 2]))

dispatcher = Dispatcher([version])
order = WorkOrder("W1", "v1", Point(0, 0), Point(7, 0), depart=101,
                  waypoints=[(Point(5, 0), 109), (Point(7, 0), 111)])
result = dispatcher.dispatch(order)
```

The sample returns `result.status == "dispatched"`, `result.arrival == 110`, and
uses the approved detour because a two-second crossing that reaches the door at
103 would end at 105, after the 104 close.  `result.itinerary` contains
`move`/`wait` items with order id, start/end points, start/end times and the
actual ticket.  `dispatcher.validate(result, order)` checks the itinerary
against the order.

Permit history is versioned per door and per map version:

```python
dispatcher.hold_permit("v1", "D1", at=103)            # keep the current ticket
dispatcher.revoke_permit("v1", "D1", at=104)          # no ticket after 104
dispatcher.change_permit_window("v1", "D1", 106, 110, at=105)
```

Tickets are half-open `[start, end)` windows.  A crossing must fit wholly
inside one window and uses the ticket in force when the crossing starts.  A
revocation at 104 therefore does not rewrite a crossing already under way, but
later orders use the current state.  An approved door route that cannot be
crossed and has no approved detour returns `status="stopped"` with
`reason="door_permit_revoked_no_detour"`.

Historical records are kept by record id:

```python
record_id = result.record_id
reopened = dispatcher.reopen(record_id)        # original permits and timing
reopened = dispatcher.reopen_version(record_id, version="v1")
```

`reopen` never recalculates evidence.  Version changes across the life of an
order are reported as `reason="version_mismatch"` instead of silently using
another version's doors.

The static route remains available independently:

```python
version.static_route(Point(0, 0), Point(7, 0))
dispatcher.static_route("v1", Point(0, 0), Point(7, 0))
```

For the 8-row, 9-column unit-square grid with two metre clearance use
`build_grid_version("g1", 8, 9)`.  Dispatch does not build a visibility graph
unless a static route is explicitly requested, so one hundred consecutive
integer-second orders are dispatched without graph-build cost.

### Local replay

`pyvisgraph.replay` reads and writes local JSON only:

```
python -m pyvisgraph.replay scenario.json --save-records records.json
python -m pyvisgraph.replay --replay records.json --record-id 'W1#1'
```

Scenario keys and the full schema are documented at the top of
`pyvisgraph/replay.py`.  Replay output includes the original order id, every
itinerary item, the adopted ticket, and the reopened flag.
