Offline sampling-coverage examples
===================================

Each program starts at the known position ``(1, 0)`` and moves to ``(0, 1)``
around the centre ``(0, 0)`` on the unit circle.

Programs
--------

* ``g3_arc.gcode`` - G3 counter-clockwise quarter arc, absolute end point
  (G90) and relative centre ``I-1 J0`` (G91.1).  Arc length: ``pi/2``.
* ``g2_arc.gcode`` - G2 clockwise three-quarter arc with the same start, end
  and centre.  Arc length: ``3*pi/2``.
* ``g3_relative_end_absolute_center.gcode`` - the same geometry as
  ``g3_arc.gcode``, written with a relative end point
  (``G91 ... X-1 Y1``) and an absolute centre (``G90.1 I0 J0``).

Reviewed windows (boundaries inclusive)
---------------------------------------

* ``right``: ``[0, 1] x [-1, 1]`` - right half window
* ``upper``: ``[-1, 1] x [0, 1]`` - upper half window
* ``quad``:  ``[0, 1] x [0, 1]``  - closed first-quadrant window

Expected analytic accounts
--------------------------

============================== =========== =============== ===========
program                        right/upper quad window     union
============================== =========== =============== ===========
``g3_arc``                     pi/2 each,  pi/2 covered    pi/2
                               overlap pi/2
``g2_arc``                     pi/2 each,  two contacts,   pi
                               overlap is  zero length
                               contacts only
``g3_relative_end_absolute_*`` identical to ``g3_arc`` (same geometric arc)
============================== =========== =============== ===========

The G2 program only meets the closed first-quadrant window at its two
endpoints, so those are isolated zero-length contacts: equal start and end
coordinates on the window never count as a covered segment.

Run
---

::

    python scripts/pygcode-coverage --start 1,0 \
        --window right:0,-1,1,1 \
        --window upper:-1,0,1,1 \
        --window quad:0,0,1,1 \
        --events --svg maps/g3_arc.svg g3_arc.gcode

``maps/`` holds the generated text reports and SVG coverage maps.  The SVG
drawing uses a tessellated polyline for display only; all coverage lengths,
contacts and entry/exit events are computed analytically from the original
circle equations.
