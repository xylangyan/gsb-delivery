# frozen_string_literal: true
# Replay of cp_r(remove_destination: true, preserve: true) overlap across an
# atomic A->B symlink switch, driven through the REAL FileUtils in lib/.
# Gates sit on leaf primitives. The write-open gate parks WHILE the destination
# fd is held open (before copy_stream/close), modelling the open write handle.
$LOAD_PATH.unshift File.expand_path('../lib', __dir__)
require 'fileutils'

ROOT = ARGV[0] or raise 'need root'
VOL_A = 'vol_A'
VOL_B = 'vol_B'
FEED  = 'feed'
LIVE  = 'live'

T_OLD  = Time.at(1_000_000)
T_FEED = Time.at(2_000_000)
SEAL_BYTES = "SEAL-BYTES\n"

def build_world
  FileUtils.mkdir_p ["#{VOL_A}/lot/north", "#{VOL_B}/lot/north", "#{FEED}/lot/north", "#{FEED}/seal"]
  File.write("#{VOL_A}/lot/north/data",  "A-OLD-DATA\n")
  File.write("#{VOL_A}/lot/index",       "A-OLD-INDEX\n")
  File.write("#{VOL_B}/lot/north/data",  "B-OLD-DATA\n")
  File.write("#{VOL_B}/lot/index",       "B-OLD-INDEX\n")
  File.write("#{FEED}/lot/north/data",   "FEED-DATA\n")
  File.write("#{FEED}/lot/index",        "FEED-INDEX\n")
  [VOL_A, VOL_B].each do |v|
    FileUtils.mkdir_p ["#{v}/seal"]
    File.write("#{v}/seal/ok", SEAL_BYTES)
    File.chmod(0o644, "#{v}/seal/ok")
    File.utime(T_OLD, T_OLD, "#{v}/seal/ok")
    File.chmod(0o755, "#{v}/lot/north")
    File.utime(T_OLD, T_OLD, "#{v}/lot/north")
    File.chmod(0o644, "#{v}/lot/north/data", "#{v}/lot/index")
    File.utime(T_OLD, T_OLD, "#{v}/lot/north/data", "#{v}/lot/index")
  end
  File.write("#{FEED}/seal/ok", SEAL_BYTES) # identical bytes; mode/mtime differ
  File.chmod(0o600, "#{FEED}/seal/ok")
  File.utime(T_FEED, T_FEED, "#{FEED}/seal/ok")
  File.chmod(0o750, "#{FEED}/lot/north")
  File.utime(T_FEED, T_FEED, "#{FEED}/lot/north")
  File.chmod(0o640, "#{FEED}/lot/north/data", "#{FEED}/lot/index")
  File.utime(T_FEED, T_FEED, "#{FEED}/lot/north/data", "#{FEED}/lot/index")
  File.symlink('vol_A', LIVE)
end

class Gate
  def initialize
    @m = Mutex.new; @cv = ConditionVariable.new
    @waiting = []
    @permits = Hash.new { |h, k| h[k] = [] }
  end

  def check_in(who, op, path)
    return unless Thread.current[:gate_on]
    @m.synchronize do
      @waiting << "#{who}:#{op}:#{path}"
      @cv.broadcast
      @cv.wait(@m) until @permits[who].shift
    end
  end

  def reset!
    @m.synchronize do
      @waiting.clear
      @permits.clear
      @cv.broadcast
    end
  end

  def wait_for(pat, action = nil)
    @m.synchronize do
      deadline = Time.now + 10
      loop do
        i = @waiting.index { |l| pat.match?(l) }
        if i
          label = @waiting.delete_at(i)
          action.call if action
          @permits[label.split(':').first] << true
          @cv.broadcast
          return label
        end
        raise "timeout waiting for #{pat.inspect}; parked=#{@waiting.inspect}" if Time.now > deadline
        @cv.wait(@m, 0.2)
      end
    end
  end

  def drain
    @m.synchronize do
      until @waiting.empty?
        label = @waiting.shift
        @permits[label.split(':').first] << true
      end
      @cv.broadcast
    end
  end
end

GATE = Gate.new
module Instrument
  def self.patch!
    File.singleton_class.prepend(Module.new {
      def unlink(*p, &b); GATE.check_in(Thread.current[:who], 'unlink', p.first.to_s); super; end
      def open(p, *a, &b)
        writing = a.first.to_s.include?('w')
        f = super
        GATE.check_in(Thread.current[:who], 'openfd', p.to_s) if writing # parked holding the open fd
        f
      end
      def utime(*p, &b); GATE.check_in(Thread.current[:who], 'utime', p.last.to_s); super; end
      def chmod(*p, &b); GATE.check_in(Thread.current[:who], 'chmod', p.last.to_s); super; end
    })
    Dir.singleton_class.prepend(Module.new {
      def mkdir(p, *a, &b); GATE.check_in(Thread.current[:who], 'mkdir', p.to_s); super; end
    })
  end

  def self.reset!
    GATE.reset!
  end
end
Instrument.patch!

def worker(who)
  Thread.new do
    Thread.current[:who] = who
    Thread.current[:gate_on] = true
    yield
  end
end

# P canonical primitive order (verified by diag.rb):
#  mkdir lot, mkdir north, unlink data, openfd data, utime data, chmod data,
#  utime north(mtime), chmod north(mode), unlink index, openfd index,
#  utime index, chmod index, utime lot, chmod lot
def drive_p_through_north_mtime
  GATE.wait_for(/P:mkdir:live\/lot$/)
  GATE.wait_for(/P:mkdir:live\/lot\/north$/)
  GATE.wait_for(/P:unlink:.*data/); GATE.wait_for(/P:openfd:.*data/)
  GATE.wait_for(/P:utime:.*data/); GATE.wait_for(/P:chmod:.*data/)
  GATE.wait_for(/P:utime:live\/lot\/north$/) # mtime anchor -> lands on A
end

def drive_p_rest
  GATE.wait_for(/P:chmod:live\/lot\/north$/) # mode anchor -> lands on B
  GATE.wait_for(/P:unlink:.*index/); GATE.wait_for(/P:openfd:.*index/)
  GATE.wait_for(/P:utime:.*index/); GATE.wait_for(/P:chmod:.*index/)
  GATE.wait_for(/P:utime:live\/lot$/); GATE.wait_for(/P:chmod:live\/lot$/)
end

def drive_q_rest
  GATE.wait_for(/Q:utime:live\/seal\/ok$/); GATE.wait_for(/Q:chmod:live\/seal\/ok$/)
  GATE.wait_for(/Q:utime:live\/seal$/); GATE.wait_for(/Q:chmod:live\/seal$/)
end

def run_scenario(name)
  dir = File.join(ROOT, name)
  FileUtils.rm_rf(dir)
  FileUtils.mkdir_p(dir)
  flip = -> do
    File.symlink('vol_B', 'live.new')
    File.rename('live.new', 'live') # atomic replace: no window where live is missing
  end
  Dir.chdir(dir) do
    build_world
    Instrument.reset!
    fd_a = File.open('vol_A/seal/ok')
    fd_b = File.open('vol_B/seal/ok')
    id_a = [fd_a.stat.dev, fd_a.stat.ino]
    id_b = [fd_b.stat.dev, fd_b.stat.ino]

    p = worker('P') { FileUtils.cp_r('feed/lot', 'live', preserve: true, remove_destination: true) }
    q = worker('Q') { FileUtils.cp_r('feed/seal', 'live', preserve: true, remove_destination: true) }

    drive_p_through_north_mtime
    GATE.wait_for(/Q:mkdir:live\/seal$/) # Q entered before north mtime was set

    case name
    when 'alpha_switch_before_Q_unlink'
      flip.call                                          # live -> B before Q touches ok
      GATE.wait_for(/Q:unlink:live\/seal\/ok$/)         # unlink lands on B (B old inode kept by fd_b)
      drive_p_rest                                       # north mode -> B
      GATE.wait_for(/Q:openfd:live\/seal\/ok$/)         # new B inode created, write fd held
      drive_q_rest                                       # metadata on new B inode
    when 'beta_unlink_A_open_B'
      GATE.wait_for(/Q:unlink:live\/seal\/ok$/)         # unlink lands on A (live still A)
      flip.call                                          # switch before Q opens
      drive_p_rest                                       # north mode -> B
      GATE.wait_for(/Q:openfd:live\/seal\/ok$/)         # open truncates existing B inode in place
      drive_q_rest
    when 'gamma_open_A_then_switch'
      GATE.wait_for(/Q:unlink:live\/seal\/ok$/)         # unlink A old name (inode kept by fd_a)
      GATE.wait_for(/Q:openfd:live\/seal\/ok$/)         # creates NEW A inode; write fd held open
      flip.call                                          # switch while write handle is open
      drive_p_rest                                       # north mode -> B; then release lets Q write/close A
      drive_q_rest                                       # post-metadata now resolves to B old inode
    end
    GATE.drain
    [p, q].each(&:join)
    report(name, fd_a, fd_b, id_a, id_b)
  end
end

def st(path)
  File.stat(path)
rescue SystemCallError
  nil
end

def report(name, fd_a, fd_b, id_a, id_b)
  sa, sb = st('vol_A/seal/ok'), st('vol_B/seal/ok')
  puts "===== #{name} ====="
  puts "live -> #{File.readlink('live')}"
  { 'A/lot/north' => 'vol_A/lot/north', 'B/lot/north' => 'vol_B/lot/north' }.each do |tag, pth|
    s = File.stat(pth)
    puts "#{tag}: mtime=#{s.mtime == T_FEED ? 'FEED' : 'old'} mode=#{(s.mode & 0o777).to_s(8)}=#{s.mode & 0o777 == 0o750 ? 'FEED' : 'old'}"
  end
  [['A/data', 'vol_A/lot/north/data', 'FEED-DATA'], ['A/index', 'vol_A/lot/index', 'A-OLD-INDEX'],
   ['B/data', 'vol_B/lot/north/data', 'B-OLD-DATA'], ['B/index', 'vol_B/lot/index', 'FEED-INDEX']].each do |tag, pth, want|
    got = File.read(pth).strip
    s = File.stat(pth)
    puts "#{tag}: bytes=#{got} #{got == want ? 'OK' : 'UNEXPECTED'} mtime=#{s.mtime == T_FEED ? 'FEED' : 'old'} mode=#{(s.mode & 0o777).to_s(8)}"
  end
  [['A', sa, fd_a, id_a], ['B', sb, fd_b, id_b]].each do |vol, s, fd, open_id|
    if s.nil?
      puts "#{vol}/seal/ok: NAME GONE | opening fd alive ino=#{open_id[1]} nlink=#{fd.stat.nlink} mode=#{(fd.stat.mode & 0o777).to_s(8)}"
    else
      same = [s.dev, s.ino] == open_id
      puts "#{vol}/seal/ok: name present; same-object-as-opening-fd=#{same}; " \
           "mtime=#{s.mtime == T_FEED ? 'FEED' : (s.mtime.to_i > T_FEED.to_i ? 'OP-TIME' : 'old')} mode=#{(s.mode & 0o777).to_s(8)}; " \
           "opening-fd ino=#{open_id[1]} nlink=#{fd.stat.nlink}"
    end
  end
  live_s = st('live/seal/ok')
  puts "live/seal/ok: " + (live_s ? "present mtime=#{live_s.mtime == T_FEED ? 'FEED' : 'OLD'} mode=#{(live_s.mode & 0o777).to_s(8)} bytes=#{File.read('live/seal/ok').inspect}" : 'MISSING')
  puts
end

%w[alpha_switch_before_Q_unlink beta_unlink_A_open_B gamma_open_A_then_switch].each { |s| run_scenario(s) }
