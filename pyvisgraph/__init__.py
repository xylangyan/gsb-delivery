from __future__ import division
from pyvisgraph.graph import Point, Edge, Graph
from pyvisgraph.vis_graph import VisGraph

_ROUTE_EXPORTS = (
    'CheckpointReport', 'Leg', 'RoutePlan', 'TurnBasis', 'TurnOption',
    'format_plan', 'plan_route', 'turn_angle',
)


def __getattr__(name):
    if name in _ROUTE_EXPORTS:
        from pyvisgraph import route
        return getattr(route, name)
    raise AttributeError('module pyvisgraph has no attribute %r' % name)
