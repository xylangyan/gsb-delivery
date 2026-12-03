# Copyright 2017 Martin Olejar
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import re
from struct import unpack_from
from string import printable


class BoundedReader:
    """
    Read-only view over a fixed byte range of a larger blob.

    Every offset is relative to the package start and every access is checked
    against the package boundary, so a DTB embedded inside a concatenated
    volume can never read bytes belonging to another package.
    """

    def __init__(self, data, start: int, length: int):
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("Invalid argument type")
        if start < 0 or length <= 0 or start + length > len(data):
            raise ValueError("Bounded range is outside of the input buffer !")
        self.data = data
        self.start = start
        self.length = length
        self.end = start + length

    def check(self, rel: int, size: int = 1):
        """ Raise when [rel, rel+size) is outside of the package. """
        if rel < 0 or size < 0 or rel + size > self.length:
            raise ValueError(
                "Access at package offset {} ({} bytes) exceeds DTB boundary {}".format(
                    rel, size, self.length))

    def u32(self, rel: int) -> int:
        self.check(rel, 4)
        return unpack_from('>I', self.data, self.start + rel)[0]

    def u32_pair(self, rel: int) -> tuple:
        self.check(rel, 8)
        return unpack_from('>II', self.data, self.start + rel)

    def u64_pair(self, rel: int) -> tuple:
        self.check(rel, 16)
        return unpack_from('>QQ', self.data, self.start + rel)

    def byte_slice(self, rel: int, size: int) -> bytes:
        self.check(rel, size)
        return bytes(self.data[self.start + rel:self.start + rel + size])

    def string(self, rel: int) -> str:
        """ Read a NUL terminated string at package-relative offset. """
        end = rel
        while True:
            self.check(end, 1)
            if self.data[self.start + end] == 0:
                break
            end += 1
        return self.byte_slice(rel, end - rel).decode("ascii")


def is_string(data):
    """ Check property string validity """
    if not len(data):
        return None
    if data[-1] != 0:
        return None
    pos = 0
    while pos < len(data):
        posi = pos
        while pos < len(data) and \
              data[pos] != 0 and \
              data[pos] in printable.encode() and \
              data[pos] not in (ord('\r'), ord('\n')):
            pos += 1
        if data[pos] != 0 or pos == posi:
            return None
        pos += 1
    return True


def extract_string(data, offset=0):
    """ Extract string """
    str_end = offset
    while data[str_end] != 0:
        str_end += 1
    return data[offset:str_end].decode("ascii")


def line_offset(tabsize, offset, string):
    offset = " " * (tabsize * offset)
    return offset + string


def get_version_info(text):
    ret = dict()
    for line in text.split('\n'):
        line = line.rstrip('\0')
        if line and line.startswith('/ {'):
            break
        if line and line.startswith('//'):
            line = line.replace('//', '').replace(':', '')
            line = line.split()
            if line[0] in ('version', 'last_comp_version', 'boot_cpuid_phys'):
                ret[line[0]] = int(line[1], 0)
    return ret


def strip_comments(text):
    text = re.sub(r'//.*?(\r\n?|\n)|/\*.*?\*/', '\n', text, flags=re.S)
    return text


def split_to_lines(text):
    lines = []
    mline = str()
    for line in text.split('\n'):
        line = line.replace('\t', ' ')
        line = line.rstrip('\0')
        line = line.rstrip(' ')
        line = line.lstrip(' ')
        if not line or line.startswith('/dts-'):
            continue
        if line.endswith('{') or line.endswith(';'):
            line = line.replace(';', '')
            lines.append(mline + line)
            mline = str()
        else:
            mline += line + ' '

    return lines

