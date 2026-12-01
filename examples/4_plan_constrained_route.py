"""Plan the buoy-inspection route in metres and print the route sheet.

Run from the repository root:

    python -m pyvisgraph.route examples/buoy_scenario.json
    python -m pyvisgraph.route examples/buoy_scenario_blocked.json

Add ``--json`` for the complete machine-readable plan.
"""
import json

from pyvisgraph.route import format_plan, plan_route

SCENARIO = 'examples/buoy_scenario.json'

with open(SCENARIO) as handle:
    scenario = json.load(handle)

plan = plan_route(
    scenario['waypoints'], scenario['start'], scenario['goal'],
    scenario.get('checkpoints'), scenario.get('turn_limits'),
    scenario.get('obstacles'))

print(format_plan(plan, scenario['waypoints']))
