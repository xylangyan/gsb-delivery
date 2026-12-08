"""Measure peak resident memory of a packaging run in a fresh interpreter."""
import json
import subprocess
import sys

SCRIPT = r'''
import json, resource, sys
sys.path.insert(0, sys.argv[1])
from edi_835_parser import packaging as pk

path = sys.argv[2]
volume = pk.read_volume(path)
baseline = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
plan = pk.plan_packages([volume])
names = []
for index, package in enumerate(plan.packages, start=1):
    data = pk.build_package(package, control=index)
    names.append(len(data))
peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
scale = 1 if sys.platform == 'darwin' else 1024
baseline *= scale
peak *= scale
print(json.dumps({
    "baseline_bytes": baseline,
    "peak_bytes": peak,
    "packages": plan.package_count,
    "claims": len(plan.occurrences),
    "bytes": sum(names),
    "complete": plan.complete,
}))
'''


def measure(workspace, path):
	output = subprocess.check_output([sys.executable, '-c', SCRIPT, workspace, path], text=True)
	return json.loads(output)

if __name__ == '__main__':
	print(json.dumps(measure(sys.argv[1], sys.argv[2]), indent=2))
