# frozen_string_literal: true
# Diagnostic: log the exact primitive call order of one cp_r over feed/lot.
$LOAD_PATH.unshift File.expand_path('../lib', __dir__)
require 'fileutils'

ROOT = ARGV[0] or raise 'need root'
FileUtils.mkdir_p(File.join(ROOT, 'diag'))
Dir.chdir(File.join(ROOT, 'diag')) do
  FileUtils.rm_rf(Dir.children('.'))
  FileUtils.mkdir_p(['feed/lot/north', 'vol_A/lot/north'])
  File.write('feed/lot/north/data', 'FEED-DATA'); File.write('feed/lot/index', 'FEED-INDEX')
  File.write('vol_A/lot/north/data', 'OLD'); File.write('vol_A/lot/index', 'OLD')
  File.symlink('vol_A', 'live')

  log = []
  mod = Module.new do
    def unlink(*p, &blk); Thread.current[:log]&.<<("unlink:#{p.first}"); super; end
    def open(p, *a, &blk)
      Thread.current[:log]&.<<("open:#{p}") if a.first.to_s.include?('w')
      super
    end
    def utime(*p, &blk); Thread.current[:log]&.<<("utime:#{p.last}"); super; end
    def chmod(*p, &blk); Thread.current[:log]&.<<("chmod:#{p.last}"); super; end
  end
  dmod = Module.new do
    def mkdir(p, *a, &blk); Thread.current[:log]&.<<("mkdir:#{p}"); super; end
  end
  File.singleton_class.prepend(mod)
  Dir.singleton_class.prepend(dmod)
  Thread.current[:log] = log

  FileUtils.cp_r('feed/lot', 'live', preserve: true, remove_destination: true)
  puts log.each_with_index.map { |e, i| "#{i}: #{e}" }
end
