Archives
========

The :mod:`simplekml.archive` module converts raw collector pieces into a KML
exchange file and a signed receipt.

Each collector piece becomes a :class:`simplekml.archive.Segment`, and each
signed rule between neighbouring pieces becomes a
:class:`simplekml.archive.Join`.  A continuous join normally merges the samples
into one track; a stopped join becomes a track boundary inside the signed
container.  KML has one ``gx:interpolate`` switch per container, so a container
either connects every adjacent track join or none of them.  Tracks are always
connected internally and separate containers are never connected.

.. code-block:: python

    from simplekml.archive import (
        ABSOLUTE, CONTINUOUS, STOPPED, Join, Sample, Segment, archive)

    segments = [
        Segment('A', [Sample(0, 0, 0, 100, temperature=3),
                      Sample(1, 0, 0, 100)]),
        Segment('B', [Sample(4, 0, 0, 100, temperature=0),
                      Sample(5, 0, 0, 100, temperature=6)]),
        Segment('C', [Sample(10, 0, 0, 100), Sample(11, 0, 0, 100)]),
    ]
    joins = [Join('A', 'B', CONTINUOUS), Join('B', 'C', STOPPED)]

    kml, receipt = archive(segments, joins, kml_path='archive.kml',
                           receipt_path='archive-receipt.json')

The result is one container with two tracks: A and B are connected, and C is
disconnected by the stopped rule.  Signed height checks are attached to a join
with :class:`simplekml.archive.HeightCheck`; a container that cannot satisfy
them is refused and the receipt records the reason.  Multiple containers can be
requested explicitly with the ``containers`` argument, for example to deliver a
piece independently under a separate work order.

Every generated file is reopened before :func:`simplekml.archive.archive`
returns.  :func:`simplekml.archive.verify_archive` checks the real sample times,
intervals, coordinates, original piece sources and missing temperatures, and
confirms that cross-track joins did not add measurements.

.. automodule:: simplekml.archive
    :members:
    :undoc-members:
