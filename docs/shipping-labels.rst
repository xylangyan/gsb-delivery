Shipping label QR codes
=======================

The :py:mod:`segno.labels` module plans **one** plain QR Code for an ordered
list of original label fields, a list of approved seams and a set of reader
profiles. It is the entry point next to :py:func:`segno.make` for that class
of labels; the usual :py:func:`segno.make` entry points are unchanged.

The planning rules:

* Every original field is encoded in exactly one segment.
* An approved seam may merge two *adjacent* original fields into one segment.
  The ledger keeps the character span of every original field inside the
  merged segment, so the original columns can still be accounted for.
* Only Numeric, Alphanumeric, Byte and QR's own Kanji mode are used. A label
  never contains two symbols for two different readers.
* The version is the minimal plain (non-Micro) QR Code version which fits the
  fixed error correction level and lets every supplied reader read the label
  back in the original field order with the original combined text.

.. code-block:: python

    >>> import segno
    >>> from segno.labels import Field, make_label, Reader
    >>> plan = make_label(
    ...     [Field('a', 'A1'), Field('k', '漢'), Field('d', '7')],
    ...     readers=[Reader('legacy'), Reader('current')])
    >>> plan.version
    1
    >>> plan.segments[1].mode
    'kanji'
    >>> reader = plan.read(Reader('legacy'))
    >>> reader.text
    'A1漢7'

Field permissions and seams
---------------------------

A :py:class:`segno.labels.Field` accepts optional permitted modes and byte
encodings. Explicit permissions are exhaustive: a field approved for
``kanji`` is not silently written as byte data, and a byte field approved for
``utf-8`` only is not silently written as ISO/IEC 8859-1.

.. code-block:: python

    >>> from segno.labels import Field, Reader, make_label
    >>> field = Field('k', '漢', modes=('byte',), encodings=(('utf-8', True),))
    >>> plan = make_label([field], readers=[Reader('current')])
    >>> plan.segments[0].eci
    26

The legacy station reads byte data as ISO/IEC 8859-1 and ignores the ECI
indicator; the current station honours the ECI indicator which is valid for
that segment and falls back to ISO/IEC 8859-1 without one. A UTF-8 byte
variant of ``漢`` can therefore be read by the current station but not be
shared with the legacy station, while a dedicated Kanji segment is shared.

A :py:class:`segno.labels.Seam` approves merging two adjacent original fields
into one segment and lists the permitted modes (in the order they are tried)
and, optionally, the permitted byte encodings.

.. code-block:: python

    >>> from segno.labels import Field, Seam
    >>> plan = make_label([Field('a', 'A1'), Field('d', '7')],
    ...                   seams=[Seam('a', 'd', ('alphanumeric',))])
    >>> plan.segments[0].text
    'A17'

Registered bit offsets and the tail column
------------------------------------------

A reopening station (``Reader('reopen', ...)``) starts exactly at a registered
segment header. The registered position is either an explicit data bit
``offset`` counted from the beginning of the actual QR Code data bit stream
(all segment headers included, excluding the terminator and the error
correction codewords) or the name of an original field whose segment is
registered. The station receives no preceding bytes; byte data is initially
received as UTF-8 until an ECI indicator is actually seen.

The planner rejects a batch instead of silently changing an already published
offset: if the approved seams or ECI changes would move a registered segment
header, no label is delivered.

.. code-block:: python

    >>> front = Field('front', '1234', modes=('numeric', 'alphanumeric'))
    >>> back = Field('back', 'é', modes=('byte',), encodings=(('iso-8859-15', True),))
    >>> plan = make_label([front, back],
    ...                   readers=[Reader('legacy'), Reader('current'),
    ...                            Reader('reopen', offset=35)])
    >>> plan.segments[0].mode  # numeric would put the ECI at bit 28
    'alphanumeric'
    >>> plan.segments[1].start
    35

Ledger
------

:py:meth:`segno.labels.LabelPlan.ledger` is derived from the finished symbol
matrix, not from an estimate. It reports, per actually written segment, the
start bit and the actually written bit length (headers included), and for
every original field the segment it landed in, its character span and, for
byte segments, the exact bit span of the field data.

.. code-block:: python

    >>> plan.ledger()[0]['fields']
    [{'name': 'front', ..., 'segment': 0, 'start': 0, 'length': 35, ...}]

The finished symbol is a usual :py:class:`segno.QRCode` (``plan.qrcode`` /
``plan.symbol``) and can be serialized with the normal serializers.
