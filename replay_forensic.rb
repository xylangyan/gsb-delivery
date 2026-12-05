# frozen_string_literal: true

# Forensic replay for GSB1109-PERSONAL-60086.
# Runs both candidate lost-action sequences against the REAL Down::ChunkedIO.

require "digest"
require_relative "lib/down/chunked_io"

$seq = 0
EVENTS = []

def mark(msg)
  $seq += 1
  EVENTS << format("%03d %s", $seq, msg)
end

def sha(b)
  Digest::SHA256.hexdigest(b.to_s.b)[0, 12]
end

# Fixed local block enumeration with occurrence slots and original byte ranges.
# Empty blocks keep their enumeration position (zero bytes, but an occurrence).
def tracked_enumerator(blocks, tag)
  offset = 0
  Enumerator.new do |y|
    blocks.each_with_index do |block, occ|
      start_off = offset
      mark("ENUM #{tag}: yield occ=#{occ} block=#{block.inspect} orig_range=[#{start_off},#{start_off + block.bytesize}) bytes=#{block.bytesize}")
      y << block
      offset += block.bytesize
    end
    mark("ENUM #{tag}: enumerator finished (total source bytes=#{offset})")
  end
end

def store_bytes(io)
  store = io.instance_variable_get(:@store)
  return "<store not created yet>" if store.nil?
  stored = io.instance_variable_get(:@stored_bytes)
  if store.is_a?(File)
    store.pread(stored, 0).b
  else
    store.string.byteslice(0, stored).to_s.b
  end
end

def fiber_state(io)
  f = io.instance_variable_get(:@chunks_fiber)
  nxt = io.instance_variable_get(:@next_chunk)
  nxt_desc =
    if nxt.nil?
      "nil"
    elsif nxt.is_a?(String)
      nxt.inspect
    else
      "(fiber return: #{nxt.class})"
    end
  "fiber_alive=#{f&.alive?} next_chunk=#{nxt_desc} stored_bytes=#{io.instance_variable_get(:@stored_bytes)} trimmed=#{io.instance_variable_get(:@trimmed_bytes)}"
end

def show_op(label, io, result)
  if result.is_a?(String)
    mark("OP  #{label} => #{result.inspect} len=#{result.bytesize} sha256(head12)=#{sha(result)} | io.pos=#{io.pos} | store=#{store_bytes(io).inspect} | #{fiber_state(io)}")
  else
    mark("OP  #{label} => #{result.inspect} | io.pos=#{io.pos} | store=#{store_bytes(io).inspect} | #{fiber_state(io)}")
  end
  result
end

def build_io(blocks, tag)
  Down::ChunkedIO.new(
    chunks: tracked_enumerator(blocks, tag),
    on_close: -> { mark("CALLBACK on_close/source-exhaust fired (tag=#{tag})") }
  )
end

def section(title)
  mark("=" * 78)
  mark(title)
  mark("=" * 78)
end

BLOCKS = ["ab", "cde", "", "fg"].freeze

# ---------------------------------------------------------------------------
# Sequence A: gap action is eof? (pure observer, no state change)
# ---------------------------------------------------------------------------
section("SEQUENCE A  blocks=ab,cde,'',fg  gap = eof?")
io_a = build_io(BLOCKS, "A")
mark("constructed (constructor prefetched occ0 into @next_chunk)")
r_a1 = show_op("read(1)", io_a, io_a.read(1))
show_op("eof?   [lost action candidate A]", io_a, io_a.eof?)
r_a2 = show_op("read(3)", io_a, io_a.read(3))
pos_a2 = io_a.pos
show_op("rewind", io_a, io_a.rewind)
r_a4 = show_op("read(4) after rewind", io_a, io_a.read(4))
show_op("rewind again", io_a, io_a.rewind)
r_aall = show_op("read (all) after rewind", io_a, io_a.read)
show_op("eof? after full read", io_a, io_a.eof?)

# ---------------------------------------------------------------------------
# Sequence B: gap action is each_chunk taking the FIRST raw chunk then stop
# ---------------------------------------------------------------------------
section("SEQUENCE B  blocks=ab,cde,'',fg  gap = each_chunk first raw chunk then stop")
io_b = build_io(BLOCKS, "B")
mark("constructed (constructor prefetched occ0 into @next_chunk)")
r_b1 = show_op("read(1)", io_b, io_b.read(1))

raw_chunks = []
io_b.each_chunk do |chunk|
  raw_chunks << chunk
  mark("CALLBACK each_chunk received RAW chunk=#{chunk.inspect} len=#{chunk.bytesize} sha256(head12)=#{sha(chunk)} (raw block handed to the other callback)")
  break # take first chunk and stop
end
mark("each_chunk block returned after first chunk; raw_chunks=#{raw_chunks.inspect}")
r_b2 = show_op("read(3)", io_b, io_b.read(3))
pos_b2 = io_b.pos
show_op("rewind", io_b, io_b.rewind)
r_b4 = show_op("read(4) after rewind", io_b, io_b.read(4))
show_op("rewind again", io_b, io_b.rewind)
r_ball = show_op("read (all) after rewind", io_b, io_b.read)
show_op("eof? after full read", io_b, io_b.eof?)

# Variant B': callback uses each_chunk(...).first (enumerator-driven take-one)
section("SEQUENCE B' same as B but callback uses io.each_chunk.first")
io_bp = build_io(BLOCKS, "Bprime")
io_bp.read(1)
first_raw = io_bp.each_chunk.first
mark("CALLBACK each_chunk.first => RAW #{first_raw.inspect} sha=#{sha(first_raw)}")
r_bp2 = show_op("read(3)", io_bp, io_bp.read(3))
io_bp.rewind
r_bp4 = show_op("read(4) after rewind", io_bp, io_bp.read(4))

# ---------------------------------------------------------------------------
# Control: volume with only a single block "ab"
# ---------------------------------------------------------------------------
section("CONTROL  blocks=['ab'] only  (source-exhaust callback timing)")
io_c = build_io(["ab"], "C")
mark("constructed")
r_c1 = show_op("read(1) [first a delivered]", io_c, io_c.read(1))
mark(">>> on_close marker above is ordered INSIDE this read(1) call chain")
r_c2 = show_op("read(1) [next byte b still delivered]", io_c, io_c.read(1))
show_op("eof? after both bytes", io_c, io_c.eof?)
io_c.rewind
r_c3 = show_op("read(2) after rewind", io_c, io_c.read(2))

# ---------------------------------------------------------------------------
# Contradiction check: a slip claiming post-rewind "abcdefg" together with a
# prior digest proving read(3) returned "bfg" -- can one run produce both?
# ---------------------------------------------------------------------------
section("CONTRADICTION CHECK  bfg-digest slip + abcdefg rewind slip")
mark("Run B proves read(3)=bfg sha=#{sha('bfg')}; its post-rewind store can only be abfg sha=#{sha('abfg')}")
mark("Run A's full post-rewind read yields abcdefg sha=#{sha('abcdefg')} but its read(3) yields bcd sha=#{sha('bcd')}")
mark("=> no single ChunkedIO run over [ab,cde,'',fg] yields read(3)=bfg AND later rewind-read=abcdefg")

puts EVENTS.join("\n")
puts
puts "==== ASSERTIONS ===="
def check(name, cond)
  puts "#{cond ? 'PASS' : 'FAIL'}  #{name}"
  exit 1 unless cond
end

check("A: read(1) gives a", r_a1 == "a")
check("A: read(3) gives bcd (pos slip 4 / len 3)", r_a2 == "bcd")
check("A: pos immediately after read(3) == 4", pos_a2 == 4)
check("A: read(4) after rewind gives abcd", r_a4 == "abcd")
check("A: bare read after rewind gives abcdefg", r_aall == "abcdefg")

check("B: read(1) gives a", r_b1 == "a")
check("B: raw each_chunk first chunk is cde (prefetched next block)", raw_chunks == ["cde"])
check("B: read(3) gives bfg", r_b2 == "bfg")
check("B: pos immediately after read(3) == 4", pos_b2 == 4)
check("B: read(4) after rewind gives abfg", r_b4 == "abfg")
check("B: bare read after rewind gives abfg", r_ball == "abfg")
check("B': each_chunk.first raw is cde and read(3)=bfg", first_raw == "cde" && r_bp2 == "bfg" && r_bp4 == "abfg")

check("CONTROL: single-ab read(1)=a then read(1)=b", r_c1 == "a" && r_c2 == "b" && r_c3 == "ab")
puts "ALL CHECKS PASSED"
