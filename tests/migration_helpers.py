import struct as st

from compoundfiles.const import (
    COMPOUND_MAGIC, FREE_SECTOR, END_OF_CHAIN, NORMAL_FAT_SECTOR,
    DIR_STORAGE, DIR_STREAM, DIR_ROOT, COMPOUND_HEADER, DIR_HEADER,
    )

SECTOR = 512
MINI_SECTOR = 64
MINI_LIMIT = 4096


def build_cfb(entries, streams=()):
    """
    Build a minimal version-3 compound file for migration tests.

    ``entries`` is a sequence of ``(name, kind, parent)`` starting after the
    root (which is entry 0); ``kind`` is ``'storage'`` or ``'stream'``.
    ``streams`` maps directory entry numbers to bytes.
    """
    all_names = ['Root Entry'] + [entry[0] for entry in entries]
    kinds = [DIR_ROOT] + [
        DIR_STORAGE if entry[1] == 'storage' else DIR_STREAM
        for entry in entries]
    parents = [None] + [entry[2] for entry in entries]
    count = len(all_names)
    capacity = max(4, (count + 3) // 4 * 4)
    names = all_names + [''] * (capacity - count)
    kinds = kinds + [0] * (capacity - count)
    parents = parents + [None] * (capacity - count)

    dir_sectors = capacity * DIR_HEADER.size // SECTOR
    assert dir_sectors * SECTOR == capacity * DIR_HEADER.size

    # Separate normal and mini streams.
    normal = {}
    mini = {}
    for index in range(1, count):
        if kinds[index] != DIR_STREAM:
            continue
        payload = streams.get(index, b'')
        if len(payload) == 0:
            normal[index] = []
        elif len(payload) < MINI_LIMIT:
            mini[index] = payload
        else:
            normal[index] = payload

    next_sector = 1 + dir_sectors
    normal_chains = {}
    for index, payload in normal.items():
        if not payload:
            normal_chains[index] = []
            continue
        blocks = (len(payload) + SECTOR - 1) // SECTOR
        chain = list(range(next_sector, next_sector + blocks))
        next_sector += blocks
        normal_chains[index] = chain
    normal_data = {}
    for index, payload in normal.items():
        blocks = normal_chains[index]
        if blocks:
            normal_data[index] = payload.ljust(len(blocks) * SECTOR, b'\0')

    # Mini stream container: one mini chain per mini stream.
    mini_chains = {}
    position = 0
    mini_bytes = bytearray()
    for index, payload in mini.items():
        blocks = (len(payload) + MINI_SECTOR - 1) // MINI_SECTOR
        chain = list(range(position, position + blocks))
        position += blocks
        mini_chains[index] = chain
        while len(mini_bytes) < position * MINI_SECTOR:
            mini_bytes.extend(b'\0' * MINI_SECTOR)
        offset = chain[0] * MINI_SECTOR
        mini_bytes[offset:offset + len(payload)] = payload
    mini_container = []
    if mini_bytes:
        blocks = (len(mini_bytes) + SECTOR - 1) // SECTOR
        mini_container = list(range(next_sector, next_sector + blocks))
        next_sector += blocks
        mini_bytes.extend(b'\0' * (len(mini_container) * SECTOR -
                                   len(mini_bytes)))

    # Mini FAT.
    mini_fat = [FREE_SECTOR] * (len(mini_bytes) // MINI_SECTOR)
    for chain in mini_chains.values():
        for offset, block in enumerate(chain):
            mini_fat[block] = (chain[offset + 1]
                               if offset + 1 < len(chain) else END_OF_CHAIN)
    mini_fat_bytes = b''.join(st.pack('<L', value) for value in mini_fat)
    mini_fat_chain = []
    if mini_fat_bytes:
        blocks = (len(mini_fat_bytes) + SECTOR - 1) // SECTOR
        mini_fat_chain = list(range(next_sector, next_sector + blocks))
        next_sector += blocks
        mini_fat_bytes = mini_fat_bytes.ljust(blocks * SECTOR, b'\0')

    fat_sector = 0
    total_sectors = next_sector
    fat = [FREE_SECTOR] * max(total_sectors, 128)
    fat[fat_sector] = NORMAL_FAT_SECTOR
    for sector in range(1, 1 + dir_sectors):
        fat[sector] = (sector + 1 if sector < dir_sectors else END_OF_CHAIN)
    for chain in normal_chains.values():
        for offset, sector in enumerate(chain):
            fat[sector] = (chain[offset + 1]
                           if offset + 1 < len(chain) else END_OF_CHAIN)
    for chain in (mini_container, mini_fat_chain):
        for offset, sector in enumerate(chain):
            fat[sector] = (chain[offset + 1]
                           if offset + 1 < len(chain) else END_OF_CHAIN)

    # Directory tree: a right-leaning sibling chain reproduces in-order order.
    left = [FREE_SECTOR] * capacity
    right = [FREE_SECTOR] * capacity
    child = [FREE_SECTOR] * capacity
    for parent in (0,) + tuple(range(1, count)):
        kids = [index for index in range(1, count)
                if parents[index] == parent]
        if kids:
            child[parent] = kids[0]
            for offset, index in enumerate(kids):
                if offset + 1 < len(kids):
                    right[index] = kids[offset + 1]

    directory = bytearray()
    for index in range(capacity):
        if index == 0:
            start = mini_container[0] if mini_container else 0
            size = len(mini_bytes)
        elif kinds[index] == DIR_STREAM:
            payload = streams.get(index, b'')
            size = len(payload)
            if payload and len(payload) < MINI_LIMIT:
                start = mini_chains[index][0]
            elif payload:
                start = normal_chains[index][0]
            else:
                start = 0
            if size == 0:
                start = END_OF_CHAIN
        else:
            start = 0
            size = 0
        name = names[index]
        raw = name.encode('utf-16le')
        name_len = (len(name) + 1) * 2 if index < count else 0
        directory.extend(DIR_HEADER.pack(
            raw.ljust(64, b'\0')[:64],
            name_len,
            kinds[index],
            1,
            left[index],
            right[index],
            child[index],
            b'\0' * 16,
            0,
            0,
            0,
            start,
            size & 0xFFFFFFFF,
            size >> 32,
            ))

    body = bytearray()
    for sector in range(total_sectors):
        if sector == fat_sector:
            body.extend(b''.join(
                st.pack('<L', fat[offset])
                for offset in range(sector * 128, (sector + 1) * 128)
                ).ljust(SECTOR, b'\xff')[:SECTOR])
        elif 1 <= sector < 1 + dir_sectors:
            offset = (sector - 1) * SECTOR
            body.extend(directory[offset:offset + SECTOR])
        elif mini_container and sector in mini_container:
            offset = mini_container.index(sector) * SECTOR
            body.extend(mini_bytes[offset:offset + SECTOR])
        elif mini_fat_chain and sector in mini_fat_chain:
            offset = mini_fat_chain.index(sector) * SECTOR
            body.extend(mini_fat_bytes[offset:offset + SECTOR])
        else:
            found = b''
            for index, chain in normal_chains.items():
                if sector in chain:
                    offset = chain.index(sector) * SECTOR
                    found = normal_data[index][offset:offset + SECTOR]
                    break
            body.extend(found.ljust(SECTOR, b'\0'))

    difat = [FREE_SECTOR] * 109
    difat[0] = fat_sector
    header = COMPOUND_HEADER.pack(
        COMPOUND_MAGIC, b'\0' * 16, 3, 3, 0xFFFE, 9, 6, b'\0' * 6,
        0, 1, 1, 0, MINI_LIMIT,
        (mini_fat_chain[0] if mini_fat_chain else END_OF_CHAIN),
        len(mini_fat_chain),
        END_OF_CHAIN, 0) + b''.join(st.pack('<L', value) for value in difat)
    assert len(header) == SECTOR
    return header + bytes(body)
