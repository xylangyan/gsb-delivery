#!/usr/bin/env ruby
# frozen_string_literal: true

# Deterministic lock/inode audit for the PStore forensic review.
# It only creates files under forensic-review/runs/lock-audit and uses real
# separate Ruby processes for the lock holder and probe/waiter.

require "json"
require "fileutils"
require "digest"
require "rbconfig"
require_relative "../lib/pstore"

ROOT = File.expand_path("..", __dir__)
DIR = File.join(ROOT, "forensic-review", "runs", "lock-audit")
VERIFY = File.join(ROOT, "forensic-review", "verification")
FileUtils.mkdir_p(DIR)
FileUtils.mkdir_p(VERIFY)

RESULT_PATH = File.join(VERIFY, "lock-audit.json")
result = { ruby: RUBY_VERSION, platform: RUBY_PLATFORM, checks: [] }

def write_json(path, object)
  File.write(path, JSON.pretty_generate(object))
end

def wait_for_file(path, timeout: 5)
  deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + timeout
  until File.exist?(path)
    raise "timed out waiting for #{path}" if Process.clock_gettime(Process::CLOCK_MONOTONIC) > deadline
    sleep 0.01
  end
end

def stat_identity(path)
  stat = File.stat(path)
  { path: File.expand_path(path), dev: stat.dev, ino: stat.ino, size: stat.size, mode: format("0%o", stat.mode & 0o7777) }
end

def contention_error?(probe_result)
  return false if probe_result["acquired"]
  error_class = probe_result["error_class"]
  [Errno::EAGAIN.name, Errno::EWOULDBLOCK.name].include?(error_class)
end

def run_nonblock_probe(path)
  response = File.join(DIR, "probe-result-#{Process.pid}.json")
  FileUtils.rm_f(response)
  pid = Process.fork do
    begin
      file = File.new(path, mode: IO::RDWR | IO::BINARY)
      flock_return = file.flock(File::LOCK_EX | File::LOCK_NB)
      acquired = flock_return == 0
      write_json(response, { acquired: acquired, flock_return: flock_return, dev: file.stat.dev, ino: file.stat.ino })
      file.close
    rescue Errno::EAGAIN, Errno::EWOULDBLOCK => error
      write_json(response, { acquired: false, flock_return: nil, error_class: error.class.name, errno: error.errno })
    rescue => error
      write_json(response, { acquired: false, flock_return: nil, error_class: error.class.name, message: error.message })
    end
  end
  Process.wait(pid)
  JSON.parse(File.read(response))
end

# Check 1: an exclusive flock on one inode blocks another exclusive lock.
formal = File.join(DIR, "formal-lock-case.pstore")
File.binwrite(formal, Marshal.dump({ "lock_case" => "original" }))
ready = File.join(DIR, "holder-ready-1")
release = File.join(DIR, "holder-release-1")
check = File.join(DIR, "holder-check-1")
check_done = File.join(DIR, "holder-check-done-1")
identity_response = File.join(DIR, "holder-identity-1.json")
[ready, release, check, check_done, identity_response].each { |path| FileUtils.rm_f(path) }

old_identity = stat_identity(formal)
holder_pid = Process.fork do
  file = File.new(formal, mode: IO::RDWR | IO::BINARY)
  file.flock(File::LOCK_EX)
  File.write(ready, Process.pid.to_s)
  loop do
    if File.exist?(check) && !File.exist?(check_done)
      write_json(identity_response, {
        holder_dev: file.stat.dev,
        holder_ino: file.stat.ino,
        path_dev: File.stat(formal).dev,
        path_ino: File.stat(formal).ino,
        identical_to_path: File.identical?(file, formal)
      })
      File.write(check_done, "1")
    end
    break if File.exist?(release)
    sleep 0.01
  end
  file.close
end

wait_for_file(ready)
probe_while_old_locked = run_nonblock_probe(formal)

# Check 2: rename changes the path identity while the old inode lock remains held.
replacement = File.join(DIR, "replacement-ultra-temp.pstore")
File.binwrite(replacement, Marshal.dump({ "lock_case" => "ultra-replacement" }))
File.rename(replacement, formal)
new_identity_after_rename = stat_identity(formal)
File.write(check, "1")
wait_for_file(check_done)
holder_identity = JSON.parse(File.read(identity_response))
probe_new_path_while_old_inode_locked = run_nonblock_probe(formal)

File.write(release, "1")
Process.wait(holder_pid)
result[:checks] << {
  name: "exclusive_flock_conflicts_on_same_inode",
  old_path_identity: old_identity,
  probe_while_holder_locks_old_inode: probe_while_old_locked,
  expected: "second LOCK_EX|LOCK_NB does not acquire the locked inode",
  passed: probe_while_old_locked["acquired"] == false &&
          (probe_while_old_locked["flock_return"] == false || contention_error?(probe_while_old_locked))
}

result[:checks] << {
  name: "rename_replaces_path_inode_but_old_lock_remains_on_old_inode",
  old_path_identity: old_identity,
  identity_after_rename: new_identity_after_rename,
  holder_reports_after_rename: holder_identity,
  probe_current_new_path_while_old_holder_alive: probe_new_path_while_old_inode_locked,
  expected: "path inode changes; holder handle is no longer identical to path; new path lock is available",
  passed: new_identity_after_rename[:ino] != old_identity[:ino] &&
          holder_identity["identical_to_path"] == false &&
          probe_new_path_while_old_inode_locked["acquired"] == true
}

# Check 3: actual PStore.open_and_lock_file rechecks identity after a blocked lock.
wait_path = File.join(DIR, "pstore-wait-formal.pstore")
File.binwrite(wait_path, Marshal.dump({ "wait_case" => "old" }))
wait_ready = File.join(DIR, "wait-holder-ready")
wait_release = File.join(DIR, "wait-holder-release")
wait_result = File.join(DIR, "pstore-waiter-result.json")
[wait_ready, wait_release, wait_result].each { |path| FileUtils.rm_f(path) }
wait_old_identity = stat_identity(wait_path)

wait_holder_pid = Process.fork do
  file = File.new(wait_path, mode: IO::RDWR | IO::BINARY)
  file.flock(File::LOCK_EX)
  File.write(wait_ready, Process.pid.to_s)
  until File.exist?(wait_release)
    sleep 0.01
  end
  file.close
end
wait_for_file(wait_ready)

waiter_pid = Process.fork do
  begin
    store = PStore.new(wait_path)
    locked_file = store.send(:open_and_lock_file, wait_path, false)
    begin
      write_json(wait_result, {
        returned: true,
        final_dev: locked_file.stat.dev,
        final_ino: locked_file.stat.ino,
        identical_to_path: File.identical?(locked_file, wait_path),
        size: locked_file.size
      })
    ensure
      locked_file.close
    end
  rescue => error
    write_json(wait_result, { returned: false, error_class: error.class.name, message: error.message })
  end
end

sleep 0.25
wait_replacement = File.join(DIR, "wait-replacement.pstore")
File.binwrite(wait_replacement, Marshal.dump({ "wait_case" => "new-after-rename" }))
File.rename(wait_replacement, wait_path)
wait_new_identity = stat_identity(wait_path)
File.write(wait_release, "1")

waiter_status = nil
deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + 10
loop do
  pid, status = Process.wait2(waiter_pid, Process::WNOHANG)
  if pid == waiter_pid
    waiter_status = status
    break
  end
  raise "PStore identity-recheck waiter timed out" if Process.clock_gettime(Process::CLOCK_MONOTONIC) > deadline
  sleep 0.02
end
Process.wait(wait_holder_pid)
waiter_result = JSON.parse(File.read(wait_result))
result[:checks] << {
  name: "pstore_open_and_lock_file_retries_after_rename",
  old_path_identity: wait_old_identity,
  identity_after_rename: wait_new_identity,
  waiter_status_exited: waiter_status&.exited?,
  waiter_result: waiter_result,
  expected: "blocked opener acquires old inode, sees identity mismatch, loops, returns current inode",
  passed: waiter_result["returned"] == true &&
          waiter_result["identical_to_path"] == true &&
          waiter_result["final_ino"] == wait_new_identity[:ino] &&
          wait_new_identity[:ino] != wait_old_identity[:ino]
}

result[:all_passed] = result[:checks].all? { |check| check[:passed] }
write_json(RESULT_PATH, result)
puts JSON.pretty_generate(result)
exit(result[:all_passed] ? 0 : 1)
