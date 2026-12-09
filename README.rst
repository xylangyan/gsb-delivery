=======
pygcode
=======

GCODE Parser for Python

Currently in development, ``pygcode`` is a low-level GCode interpreter
for python.


Installation
============

Install using ``pip``

``pip install pygcode``

or `download directly from PyPi <https://pypi.python.org/pypi/pygcode>`__


Documentation
=============

`Check out the wiki <https://github.com/fragmuffin/pygcode/wiki>`__ for documentation.

Offline Rehearsal
=================

``pygcode.rehearsal`` adds a local-only trial-run engine on top of
``Machine`` (no hardware I/O):

- ``WorkpieceTicket`` holds a work-coordinate origin and a closed
  ``[low, high]`` interval per axis. The ticket constrains the entire
  motion of every block, evaluated in work coordinates so G54-G59.3
  origins and G92 offsets are handled correctly.
- ``RehearsalMachine`` samples the true path of every block, including
  G2/G3 arcs on the active G17/G18/G19 plane, helical/non-planar axis
  motion in an arc block, and G90/G91 positioning.
- A block that leaves the ticket is rejected: the real out-of-range
  witness is retained in ``history`` for review, but the block's
  position, modes and extrema are not adopted. A branch made with
  ``branch()`` keeps its own state and can continue independently.
- ``checkpoint()``/``restore()`` store reopenable versions; a copy only
  carries the active state and its own later changes.

Run the worked demonstration (work offsets, upper/lower arc rejection,
planes, incremental moves and checkpoints) with::

    python scripts/pygcode-rehearse
