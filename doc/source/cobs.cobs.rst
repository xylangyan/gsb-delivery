
:mod:`cobs.cobs`—COBS Encoding and Decoding
============================================

.. module:: cobs.cobs
   :synopsis: Consistent Overhead Byte Stuffing (COBS)
.. moduleauthor:: Craig McQueen
.. sectionauthor:: Craig McQueen

This module provides functions for encoding and decoding byte strings using
the COBS encoding method.

In Python 2.x, the input type to the functions must be a byte string. Unicode
strings may *appear* to work at first, but only if they can be automatically
encoded to bytes using the ``ascii`` encoding. So Unicode strings should not be
used.

In Python 3.x, byte strings are acceptable input. Types that implement the
buffer protocol, providing a simple buffer of bytes, are also acceptable. Thus
types such as ``bytearray`` and ``array('B',...)`` are accepted input. The
output type is always a byte string.


:func:`encode` -- COBS encode
-----------------------------

The function encodes a byte string according to the COBS encoding method.

..  function:: encode(data)

    :param data:    Data to encode.
    :type data:     byte string

    :return:        COBS encoded data.
    :rtype:         byte string

    The COBS encoded data is guaranteed not to contain zero ``b'\x00'`` bytes.

    The encoded data length will always be at least one byte longer than the
    input length. Additionally, it *may* increase by one extra byte for every
    254 bytes of input data.


:func:`decode` -- COBS decode
-----------------------------

The function decodes a byte string according to the COBS method.

..  function:: decode(data)

    :param data:    COBS encoded data to decode.
    :type data:     byte string

    :return:        Decoded data.
    :rtype:         byte string

    If a zero ``b'\x00'`` byte is found in the encoded input data, a
    ``cobs.cobs.DecodeError`` exception will be raised.
    
    If the final length code byte in the encoded input data is not followed by
    the expected number of data bytes, this is an invalid COBS encoded data
    input, and ``cobs.cobs.DecodeError`` is raised.


``__version__`` -- package version information
----------------------------------------------

..  data:: __version__

    The variable contains the package version number as a string.


..  _cobs-examples:

Examples
^^^^^^^^

Basic usage example, in Python 2.x using byte string inputs::

    >>> from cobs import cobs

    >>> encoded = cobs.encode(b'Hello world\x00This is a test')
    >>> encoded
    '\x0cHello world\x0fThis is a test'

    >>> cobs.decode(encoded)
    'Hello world\x00This is a test'


For Python 3.x, input cannot be Unicode strings. Byte strings are acceptable
input. Also, any type that implements the buffer protocol, providing a single
block of bytes, is also acceptable as input::

    >>> from cobs import cobs
    >>> encoded = cobs.encode(bytearray(b'Hello world\x00This is a test'))
    >>> encoded
    b'\x0cHello world\x0fThis is a test'
    >>> cobs.decode(encoded)
    b'Hello world\x00This is a test'


Streaming encode
----------------

:class:`StreamEncoder` encodes one frame incrementally. Source data may be
supplied in arbitrarily sized chunks, and the caller signals the end of the
frame explicitly. The encoder only returns bytes whose value is already fixed,
and never repeats bytes it has already returned. No framing ``0x00`` delimiter
is produced; the caller writes it after the frame is complete.

..  class:: StreamEncoder()

    Create a streaming COBS encoder.

    ..  method:: feed(data=b'')

        :param data:    Next chunk of source data.
        :type data:     byte string
        :return:        Newly confirmed encoded bytes.
        :rtype:         byte string

        An empty chunk is a no-op and does not end the frame. The returned
        bytes are the longest prefix of the final encoding that is the same
        for every possible continuation of the frame, including a frame that
        ends immediately after this chunk.

    ..  method:: finish()

        :return:        Remaining encoded bytes.
        :rtype:         byte string

        Signal the end of the frame. The concatenation of every ``feed``
        result and the ``finish`` result is exactly what :func:`encode`
        returns for the same source data.

    ..  attribute:: checkpoint

        A fixed-size ``bytes`` object describing the encoder's current state.
        It can be saved after any chunk and used to resume the frame later::

            encoder = cobs.StreamEncoder()
            head = encoder.feed(b'...')
            saved = bytes(encoder.checkpoint)
            encoder = cobs.StreamEncoder.from_checkpoint(saved)
            tail = encoder.feed(b'...') + encoder.finish()

        ``checkpoint`` is also callable and can be retrieved with
        ``getstate()``. ``from_state()`` and ``resume()`` are aliases for
        ``from_checkpoint()``. The checkpoint carries the source and output
        byte counts and at most one pending block of 254 source bytes, so the
        original input is not needed to resume.

    The encoder accepts any bytes-like buffer, rejects Unicode strings, and
    refuses further non-empty input after :meth:`finish`.
