# GcodeParser

A simple gcode parser that can be used to parse a gcode file into python `GcodeLine` objects.

The structure of the python object is:

`G1 X10 Y-2.5 ; this is a comment`

```python
GcodeLine(
  command = ('G', 1),
  params = {'X': 10, 'Y': -2.5},
  comment = 'this is a comment',
  line_index = 0,
  type = Commands.MOVE # Commands.MOVE, Commands.COMMENT, Commands.OTHER, Commands.TOOLCHANGE
)
```

## Install

```
pip install gcodeparser
```

Alternatively:

```
pip install -e "git+https://github.com/AndyEveritt/GcodeParser.git@master#egg=gcodeparser"
```

## Usage

```python
from gcodeparser import parse_gcode_lines

# Recommended: iterate over lines in a file
with open('my_gcode.gcode', 'r') as f: # note that file should be open during iteration
    for line in parse_gcode_lines(f, include_comments=False):
        print(line)

# Alternative: open gcode file and parse lines into a list without iteration
with open('my_gcode.gcode', 'r') as f:
    lines = list(parse_gcode_lines(f, include_comments=False))

# Also, we can convert string to parsed lines
with open('my_gcode.gcode', 'r') as f:
    gcode = f.read()
lines = list(parse_gcode_lines(gcode, include_comments=False))
```

_output:_

```py
[GcodeLine(command=('G', 10), params={'P': 0, 'R': 0, 'S': 0}, comment='sets the standby temperature'),
 GcodeLine(command=('G', 29), params={'S': 1}, comment=''),
 GcodeLine(command=('T', 0), params={}, comment=''),
 GcodeLine(command=('G', 21), params={}, comment='set units to millimeters'),
 GcodeLine(command=('G', 90), params={}, comment='use absolute coordinates'),
 GcodeLine(command=('M', 83), params={}, comment='use relative distances for extrusion'),
 GcodeLine(command=('G', 1), params={'E': -0.6, 'F': 3600.0}, comment=''),
 GcodeLine(command=('G', 1), params={'Z': 0.45, 'F': 7800.0}, comment=''),
 GcodeLine(command=('G', 1), params={'Z': 2.35}, comment=''),
 GcodeLine(command=('G', 1), params={'X': 119.575, 'Y': 89.986}, comment=''),
 GcodeLine(command=('G', 1), params={'Z': 0.45}, comment=''),
 GcodeLine(command=('G', 1), params={'E': 0.6, 'F': 3600.0}, comment=''),
 GcodeLine(command=('G', 1), params={'F': 1800.0}, comment=''),
 GcodeLine(command=('G', 1), params={'X': 120.774, 'Y': 88.783, 'E': 0.17459}, comment=''),
 GcodeLine(command=('G', 1), params={'X': 121.692, 'Y': 88.145, 'E': 0.11492}, comment=''),
 GcodeLine(command=('G', 1), params={'X': 122.7, 'Y': 87.638, 'E': 0.11596}, comment=''),
 GcodeLine(command=('G', 1), params={'X': 123.742, 'Y': 87.285, 'E': 0.11317}, comment=''),
 ...
]
```

### Include Comments

`parse_gcode_lines()` takes a second argument called `include_comments` which defaults to `False`. If this is set to `True` then any line from the gcode file which only contains a comment will also be included in the output.

```python
from gcodeparser import parse_gcode_lines

gcode = """G1 X1 ; this comment is always included
; this comment will only be included if `include_comments=True`"""

lines = list(parse_gcode_lines(gcode, include_comments=True))
```

If `include_comments` is `True` then the comment line will be in the form of:

```python
GcodeLine(
  command = (';', None),
  params = {},
  comment = 'this comment will only be included if `include_comments=True`',
)
```

### Convert Command Tuple to String

The `GcodeLine` class has a property `command_str` which will return the command tuple as a string. ie `('G', 91)` -> `"G91"`.

### Changing back to Gcode String

The `GcodeLine` class has a property `gcode_str` which will return the equivalent gcode string.

> This was called `to_gcode()` in version 0.0.6 and before.

### Retrieving Params

To retrieve a param, use the method `get_param(param: str, return_type=None, default=None)` which
returns the value of the param if it exists, otherwise it will the `default` value.
If `return_type` is set, the return value will be type cast.

```python
line.get_param('X')
```

### Updating Params

To update a param, use the method `update_param(param: str, value: int | float)`

```python
line.update_param('X', 10)
```

If the param does not exist, it will return `None` else it will return the updated value.

### Deleting Params

To delete a param, use the method `delete_param(param: str)`

```python
line.delete_param('X')
```

### Converting to DataFrames

If for whatever reason you want to convert your list of `GcodeLine` objects into a pandas dataframe:

```python
from gcodeparser import parse_gcode_lines
import pandas as pd

with open('my_gcode.gcode', 'r') as f:
    lines = list(parse_gcode_lines(f))
df = pd.DataFrame(lines)
```

## Motion zone audit

`gcodeparser.motion` audits the XY toolpath of archived records against a
rectangular inspection zone in device millimetres.  It tracks `G20`/`G21`,
`G90`/`G91`, `G92`, `G10 L2`/`L20` and `G53`, so work-offset changes never
count as travel and the same device path is reported regardless of how the
record expresses its coordinates.

```python
from gcodeparser import Zone, audit_gcode

audit = audit_gcode("G90\nG1 X15 Y15\n", Zone(10, 20, 10, 20))
audit.travel_in        # length travelled inside the rectangle
audit.travel_out       # length travelled outside it
audit.x_travel_in      # X-axis component inside
audit.entries, audit.exits
audit.segments         # retained entries/exits, grazes, reversals, provenance
```

`segments` is bounded (the latest ordinary segment plus every notable event);
`segments_dropped` counts segments that were superseded or evicted. Totals and
event counts always cover the entire record.

Every retained segment includes the physical `line`, the originating
`command` and the original `command_line`.  Edge-following moves are reported
as boundary grazes instead of inside mileage, and reversals are counted
separately for the 2D path and for each axis.

### Losing a line or resuming a shift

A malformed line (or, with `strict_tail=True`, an unterminated executable
last line) stops interpretation at that line.  The report is then
`truncated` and `complete_through_line` names the last fully confirmed line;
all counters and segments before it remain final and independent.

```python
from gcodeparser import AuditCheckpoint, audit_volumes

report, checkpoint = audit_volumes(
    ["shift-1.gcode", "shift-2.gcode"], zone, checkpoint_path="audit.json"
)
```

Passing the returned `checkpoint` (or `AuditCheckpoint.load("audit.json")`)
to a later `audit_volumes` call starts at the next unaudited physical line
using its byte offset.  Volumes already represented in the checkpoint are not
reopened, and the result is identical to one independent read of the complete
archive.  The checkpoint holds only modal state, counters and bounded retained
events; neither results nor checkpoints retain every motion segment.

### CLI

```
gcode-audit --zone 10 20 10 20 shift-1.gcode shift-2.gcode --checkpoint-out audit.json
gcode-audit --zone 10 20 10 20 shift-1.gcode shift-2.gcode --checkpoint-in audit.json
```
