# frozen_string_literal: true

# Builds the faithful intake ("original") package kept in the receiving system.
#
# Four one-byte members, body byte 0x41 ("A") for every member:
#   1. m0-zero-sec   : mtime = Unix epoch second 0, no fractional part
#   2. m0-nsec       : mtime = 0 s + 123456789 ns, carried in a PAX record
#   3. atime-undeclared : original PAX member whose extended header has NO atime key
#   4. atime-explicit-zero : original PAX member whose extended header literally
#      writes atime=0 (an explicitly registered zero, distinct from "not set")
#
# The PAX extended header is hand-built so that atime=0 is physically present;
# libarchive's own writer refuses to emit a zero-valued atime, which is exactly
# the behavior under test later.

require "fileutils"

BLOCK = 512
BODY = "A".b
ORIGINAL_PATH = File.expand_path("original_pax.tar", __dir__)

def octal_field(value, width)
  format("%0#{width - 1}o", value).b + "\x00".b
end

def pax_record(key, value)
  suffix = "#{key}=#{value}\n".b
  length = suffix.bytesize + 2
  loop do
    candidate = "#{length} #{suffix}".b
    return candidate if candidate.bytesize == length

    length = candidate.bytesize
  end
end

def ustar_header(name:, size:, mtime:, typeflag:, linkname: "")
  header = "\x00".b * BLOCK
  header[0, 100] = name.b.ljust(100, "\x00")
  header[100, 8] = octal_field(0644, 8)
  header[108, 8] = octal_field(0, 8)
  header[116, 8] = octal_field(0, 8)
  header[124, 12] = octal_field(size, 12)
  header[136, 12] = octal_field(mtime, 12)
  header[148, 8] = " " * 8
  header[156, 1] = typeflag.b
  header[157, 100] = linkname.b.ljust(100, "\x00")
  header[257, 6] = "ustar\x00".b
  header[263, 2] = "00".b
  header[265, 32] = "".b.ljust(32, "\x00")
  header[297, 32] = "".b.ljust(32, "\x00")
  header[329, 8] = octal_field(0, 8)
  header[337, 8] = octal_field(0, 8)

  checksum = header.bytes.sum
  header[148, 8] = format("%06o", checksum).b + "\x00 ".b
  header
end

def pad(bytes)
  remainder = bytes.bytesize % BLOCK
  remainder.zero? ? bytes : bytes + ("\x00".b * (BLOCK - remainder))
end

def regular_member(name, mtime)
  ustar_header(name: name, size: BODY.bytesize, mtime: mtime, typeflag: "0") + pad(BODY)
end

def pax_member(name, records, mtime:)
  extended = records.map { |key, value| pax_record(key, value) }.join
  x_header = ustar_header(
    name: "PaxHeader/#{name}",
    size: extended.bytesize,
    mtime: mtime,
    typeflag: "x"
  )
  x_header + pad(extended) + regular_member(name, mtime)
end

FileUtils.mkdir_p(File.dirname(ORIGINAL_PATH))

volume = +"".b
# 1. plain ustar member, mtime exactly epoch second 0
volume << regular_member("m0-zero-sec.bin", 0)
# 2. fractional mtime preserved only through a PAX mtime record
volume << pax_member("m0-nsec.bin", { "mtime" => "0.123456789" }, mtime: 0)
# 3. PAX member with an extended header but no atime key -> atime undeclared
volume << pax_member("atime-undeclared.bin", { "mtime" => "0" }, mtime: 0)
# 4. PAX member whose extended header explicitly registers atime=0
volume << pax_member("atime-explicit-zero.bin", { "atime" => "0", "mtime" => "0" }, mtime: 0)
volume << ("\x00".b * BLOCK * 2)

File.binwrite(ORIGINAL_PATH, volume)
puts "wrote #{ORIGINAL_PATH} (#{volume.bytesize} bytes)"
