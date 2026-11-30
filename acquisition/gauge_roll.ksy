meta:
  id: gauge_roll
  title: Old-instrument acquisition roll, flat fixed cell layout
  endian: be
  license: MIT
doc: |
  The roll is a flat sequence of u1 cells. The same bytes are exposed in two
  views: the header view reads each cell as u1, the calibration view splits it
  into two 4-bit big-endian fields (nibble_pair). Fixed-length substreams open
  windows on a parent stream via the runtime SubIO and participate in the
  normal write-back chain (fixed_substream, parameterized by length).
seq:
  - id: cells
    type: cell
    repeat: eos
types:
  cell:
    seq:
      - id: value
        type: u1
  nibble_pair:
    seq:
      - id: high
        type: b4
      - id: low
        type: b4
  fixed_substream:
    params:
      - id: length
        type: u4
    seq:
      - id: cells
        type: cell
        repeat: expr
        repeat-expr: length
