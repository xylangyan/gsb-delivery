"""Build the CP932/64-byte/28-block redaction fixture used by tests."""
import os
import struct


FIELDS = [
    ('ID', 'N', 4),
    ('MEMO', 'M', 4),
]


def _record(row, pointer, deleted=False, text=b''):
    status = b'*' if deleted else b' '
    ident = str(row).encode('ascii').rjust(4, b' ')
    memo = struct.pack('<I', pointer) if isinstance(pointer, int) else pointer
    return status + ident + memo


def write_pair(directory, name='sample'):
    dbf_path = os.path.join(directory, name + '.dbf')
    fpt_path = os.path.join(directory, name + '.fpt')
    block_size = 64
    field_lengths = [length for (_n, _t, length) in FIELDS]
    headerlen = 32 + 32 * len(FIELDS) + 1
    recordlen = 1 + sum(field_lengths)
    numrecords = 7

    header = bytearray(headerlen)
    header[0] = 0x30
    header[1:4] = bytes([114, 8, 2])
    struct.pack_into('<L', header, 4, numrecords)
    struct.pack_into('<H', header, 8, headerlen)
    struct.pack_into('<H', header, 10, recordlen)
    header[29] = 0x13
    offset = 32
    address = 1
    for (field_name, field_type, length) in FIELDS:
        raw_name = field_name.encode('ascii')
        header[offset:offset + 11] = raw_name.ljust(11, b'\0')
        header[offset + 11:offset + 12] = field_type.encode('ascii')
        struct.pack_into('<L', header, offset + 12, address)
        header[offset + 16] = length
        offset += 32
        address += length
    header[offset:offset + 1] = b'\r'

    records = [
        _record(1, 8),
        _record(2, 12),
        _record(3, 13),
        _record(4, 14),
        _record(5, 20),
        _record(6, 21),
        _record(7, 8, deleted=True),
    ]
    with open(dbf_path, 'wb') as outfile:
        outfile.write(bytes(header))
        for record in records:
            outfile.write(record)
        outfile.write(b'\x1a')

    total_blocks = 28
    image = bytearray(block_size * total_blocks)
    struct.pack_into('>L', image, 0, total_blocks)
    struct.pack_into('>H', image, 6, block_size)

    def memo(block, memo_type, payload):
        start = block * block_size
        struct.pack_into('>LL', image, start, memo_type, len(payload))
        image[start + 8:start + 8 + len(payload)] = payload

    memo(8, 1, ('α' * 40).encode('cp437'))
    memo(12, 1, b'old row 2')
    memo(13, 1, b'old row 3')
    memo(14, 1, b'old row 4')
    memo(20, 1, b'old row 5')
    memo(21, 1, b'old row 6')
    signed = bytes(bytearray(range(128)))
    image[18 * block_size:20 * block_size] = signed
    with open(fpt_path, 'wb') as outfile:
        outfile.write(bytes(image))
    return dbf_path, fpt_path, signed
