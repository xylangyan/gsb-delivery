# frozen_string_literal: true

require "fileutils"
require "timeout"
require_relative "types"
require_relative "scenario"
require_relative "identity"
require_relative "graph"

module Open3
  module Preflight
    # Executes one candidate configuration against the REAL native spawn path
    # (the same Process.spawn / pipe wiring that Open3.pipeline uses).
    #
    # Safety model:
    #   * All receiver writes go to sandbox replica files under the run dir.
    #     The operator's formal receiver handles are only inspected by
    #     IdentityAudit; this runner never opens their paths for writing.
    #   * Every parent-side pipe end is closed after spawn except the single
    #     write end a candidate explicitly retains (the EOF hazard under test).
    #   * A watchdog bounds every run; blocked last stages are diagnosed rather
    #     than hanging the preflight.
    class Runner
      PIPE_READ = :r
      PIPE_WRITE = :w

      def initialize(scenario)
        @scenario = scenario
      end

      def run(candidate)
        result = CandidateResult.new(candidate)
        run_dir = File.join(@scenario.workdir, "runs", candidate.id)
        FileUtils.mkdir_p(run_dir)
        result.run_dir = run_dir
        evidence_dir = File.join(run_dir, "evidence")
        FileUtils.mkdir_p(evidence_dir)

        replica_ios = {}
        replica_paths = {}
        replica_pairs = []
        audit = IdentityAudit.new

        all_ios = []
        spawned = []
        reader_threads = []
        waiter_threads = []
        retained_write = nil

        begin
          bound_slots = collect_bound_slots(candidate)
          build_replicas!(bound_slots, run_dir, replica_ios, replica_paths, replica_pairs, audit)
          result.trial_handles = audit.handles
          result.trial_audit = audit

          stage_count = @scenario.stages.length
          hops = (stage_count - 1).times.map { IO.pipe }
          prod_r, prod_w = IO.pipe
          all_ios << prod_r << prod_w
          hops.each { |read_end, write_end| all_ios << read_end << write_end }

          first_in_io, first_input_thread = prepare_first_input!(run_dir, all_ios, reader_threads)

          err_capture = {}
          @scenario.stages.each do |stage|
            err_r, err_w = IO.pipe
            all_ios << err_r << err_w
            err_capture[stage.id] = [err_r, err_w]
          end

          product_thread = safe_reader(prod_r)
          reader_threads << product_thread
          err_threads = {}
          err_capture.each do |stage_id, (err_r, _err_w)|
            err_threads[stage_id] = safe_reader(err_r)
            reader_threads << err_threads[stage_id]
          end

          @scenario.stages.each_with_index do |stage, index|
            opts = {}
            opts[:in] = index.zero? ? first_in_io : hops[index - 1][0]
            opts[:out] = index == stage_count - 1 ? prod_w : hops[index][1]
            merge_candidate_redirects!(candidate, stage, opts, replica_ios)
            opts[:err] = err_capture[stage.id][1] unless opts.key?(:err)

            begin
              pid = Process.spawn(*stage.command, opts)
            rescue ArgumentError => e
              result.native_spawn_error = {
                error_class: e.class.name,
                message: e.message,
                stage: stage.id
              }
              result.fd_events << "Process.spawn(#{stage.id}) rejected: #{e.class}: #{e.message}"
              break
            rescue Errno::ENOENT => e
              result.native_spawn_error = {
                error_class: e.class.name, message: e.message, stage: stage.id
              }
              result.fd_events << "Process.spawn(#{stage.id}) missing executable: #{e.message}"
              break
            end
            spawned << [stage, pid]
            result.fd_events << "spawned #{stage.id} pid=#{pid} opts=spawn-redirects"
            waiter = Process.detach(pid)
            waiter_threads << [stage, pid, waiter]
          end

          if result.native_spawn_error.nil?
            retained_write = close_parent_ends_after_spawn!(
              candidate: candidate,
              hops: hops,
              prod_w: prod_w,
              first_in_io: first_in_io,
              err_capture: err_capture,
              result: result
            )

            observe_eof_and_outputs!(
              result: result,
              candidate: candidate,
              product_thread: product_thread,
              err_threads: err_threads,
              retained_write: retained_write
            )
            reap_stages!(waiter_threads, result)
          else
            all_ios.each { |io| io.close rescue nil }
            reap_stages!(waiter_threads, result)
          end

          collect_receiver_bytes!(bound_slots, replica_paths, result, evidence_dir)
          update_trial_positions!(audit, replica_pairs)
          dump_evidence!(result, evidence_dir, product_thread, err_threads, replica_paths)
        rescue StandardError => e
          result.run_error = { error_class: e.class.name, message: e.message,
                               backtrace: e.backtrace.first(8) }
          result.fd_events << "runner error: #{e.class}: #{e.message}"
        ensure
          kill_spawned!(spawned, result)
          reader_threads.each { |thr| thr.kill rescue nil }
          all_ios.each { |io| io.close rescue nil }
          replica_ios.each_value { |io| io.close rescue nil }
          if first_input_thread && first_input_thread.alive?
            first_input_thread.kill rescue nil
          end
        end

        result
      end

      private

      def collect_bound_slots(candidate)
        ids = []
        @scenario.stages.each do |stage|
          candidate.redirects_for(stage.id).each_value do |spec|
            case spec
            when ReceiverBinding then ids << spec.slot_id
            when ReceiverSlot then ids << spec.id
            end
          end
        end
        ids.uniq.map { |id| @scenario.receiver(id) }
      end

      def build_replicas!(slots, run_dir, ios, paths, pairs, audit)
        root = File.join(run_dir, "receivers")
        FileUtils.mkdir_p(root)
        by_id = slots.to_h { |slot| [slot.id, slot] }

        resolve_path = lambda do |slot, seen = {}|
          return paths[slot.id] if paths.key?(slot.id)
          if slot.dup_of
            base = by_id[slot.dup_of] || @scenario.receiver(slot.dup_of)
            resolve_path.call(base, seen.merge(slot.id => true))
          elsif slot.same_path_as
            base = by_id[slot.same_path_as] || @scenario.receiver(slot.same_path_as)
            resolve_path.call(base, seen.merge(slot.id => true))
          else
            File.join(root, "#{slot.id}.bin")
          end
        end

        slots.each do |slot|
          path = resolve_path.call(slot)
          paths[slot.id] = path
          slot.assign_replica_path!(path)

          io =
            if slot.dup_of
              base_io = ios[slot.dup_of]
              raise CandidateEvaluationError, "dup_of receiver #{slot.dup_of} has no replica handle" unless base_io
              base_io.dup
            elsif slot.same_path_as
              FileUtils.mkdir_p(File.dirname(path))
              File.open(path, "r+")
            else
              FileUtils.mkdir_p(File.dirname(path))
              File.open(path, "w")
            end
          ios[slot.id] = io
          pairs << [slot, io]
        end

        audit.audit_pairs(pairs, source: :replica)
      end

      def prepare_first_input!(run_dir, all_ios, reader_threads)
        if @scenario.first_input && !@scenario.first_input.empty?
          in_r, in_w = IO.pipe
          all_ios << in_r << in_w
          feeder = Thread.new do
            begin
              in_w.binmode
              in_w.write(@scenario.first_input)
            rescue Errno::EPIPE, IOError
              nil
            ensure
              in_w.close rescue nil
            end
          end
          [in_r, feeder]
        else
          null = File.open(File::NULL, "r")
          all_ios << null
          [null, nil]
        end
      end

      def merge_candidate_redirects!(candidate, stage, opts, replica_ios)
        candidate.redirects_for(stage.id).each do |port, spec|
          opts[port] = resolve_spec(spec, replica_ios)
        end
      end

      def resolve_spec(spec, replica_ios)
        case spec
        when ReceiverBinding
          replica_ios[spec.slot_id] or raise CandidateEvaluationError,
            "no replica handle for receiver #{spec.slot_id}"
        when ReceiverSlot
          replica_ios[spec.id] or raise CandidateEvaluationError,
            "no replica handle for receiver #{spec.id}"
        else
          spec
        end
      end

      def safe_reader(io)
        Thread.new do
          begin
            io.binmode
            io.read
          rescue IOError, Errno::EBADF
            "".b
          end
        end
      end

      # Closes every parent-side end after spawn, mirroring Open3's pipeline
      # fd discipline. For the EOF-hazard candidate the write end of the LAST
      # hop (the pipe feeding the final stage's stdin) is deliberately kept
      # open in the parent and returned for the watchdog/corrective-close step.
      def close_parent_ends_after_spawn!(candidate:, hops:, prod_w:, first_in_io:,
                                        err_capture:, result:)
        closers = []
        retained = nil
        last_hop_index = hops.length - 1

        hops.each_with_index do |(read_end, write_end), index|
          closers << [read_end, "hop#{index} read (stage #{index} -> #{index + 1})"]
          if candidate.retain_parent_write_end && index == last_hop_index
            retained = write_end
          else
            closers << [write_end, "hop#{index} write (stage #{index} stdout -> next stdin)"]
          end
        end
        closers << [prod_w, "product write (last stage stdout)"]
        closers << [first_in_io, "first-stage input"]
        err_capture.each do |stage_id, (_err_r, err_w)|
          closers << [err_w, "stderr capture write (#{stage_id})"]
        end

        closers.each do |io, label|
          next if io.nil? || io.closed?
          fd = io.fileno rescue "?"
          io.close
          result.fd_events << "closed parent #{label} fd=#{fd}"
        end

        if retained && !retained.closed?
          result.fd_events << "KEPT parent extra pipe write end hop#{last_hop_index}_w " \
                             "fd=#{retained.fileno} (feed into last stage) per candidate wiring policy"
          retained
        end
      end

      def observe_eof_and_outputs!(result:, candidate:, product_thread:, err_threads:, retained_write:)
        eof_timeout = @scenario.eof_timeout
        run_timeout = @scenario.timeout

        product_thread.join(candidate.retain_parent_write_end ? eof_timeout : run_timeout)
        if product_thread.alive? && candidate.retain_parent_write_end
          result.timed_out = true
          result.eof_reached = false
          result.fd_events << "EOF watchdog: last stage still blocked on stdin after #{eof_timeout}s; " \
                             "the parent-retained write end has not been closed"
          if retained_write && !retained_write.closed?
            fd = retained_write.fileno
            retained_write.close
            result.corrective_close = true
            result.fd_events << "corrective close of parent extra write end fd=#{fd}; EOF can now propagate"
          end
          product_thread.join(run_timeout)
        elsif product_thread.alive?
          result.timed_out = true
          result.eof_reached = false
          result.fd_events << "product reader did not finish within #{run_timeout}s"
        end

        product_bytes = thread_result!(product_thread)
        result.product = ByteEvidence.new(product_bytes || "".b)

        err_threads.each do |stage_id, thr|
          thr.join(run_timeout)
          bytes = thread_result!(thr)
          result.err_captures[stage_id] = ByteEvidence.new(bytes || "".b)
        end
      end

      # Returns a reader thread's captured bytes without blocking on a thread
      # that is still stuck (the watchdog already fired); such a thread is
      # killed so the preflight always returns.
      def thread_result!(thread)
        return thread.value.to_s.b unless thread.alive?
        thread.kill rescue nil
        "".b
      rescue StandardError
        "".b
      end

      def reap_stages!(waiter_threads, result)
        waiter_threads.each do |stage, pid, waiter|
          waiter.join(@scenario.timeout)
          status = waiter.value
          if status.nil?
            begin
              _pid, status = Process.wait2(pid)
            rescue Errno::ECHILD, Errno::ESRCH
              status = nil
            end
          end
          if status
            result.statuses << StageStatus.new(
              stage_id: stage.id,
              label: stage.label,
              pid: pid,
              exitstatus: status.exitstatus,
              signaled: status.signaled?,
              success: status.success?,
              timed_out: false,
              detail: status.inspect
            )
          else
            alive = begin
              Process.kill(0, pid) rescue false
            end
            if alive
              result.timed_out = true
              kill_pid(pid, result)
              result.statuses << StageStatus.new(
                stage_id: stage.id, label: stage.label, pid: pid,
                exitstatus: nil, signaled: nil, success: false, timed_out: true,
                detail: "stage did not exit within timeout; killed"
              )
            else
              result.statuses << StageStatus.new(
                stage_id: stage.id, label: stage.label, pid: pid,
                exitstatus: nil, signaled: nil, success: nil, timed_out: false,
                detail: "status unavailable (already reaped by waiter)"
              )
            end
          end
        end
      end

      def collect_receiver_bytes!(bound_slots, paths, result, evidence_dir)
        bound_slots.each do |slot|
          path = paths[slot.id]
          next unless path && File.file?(path)
          bytes = File.binread(path)
          result.receiver_bytes[slot.id] = ByteEvidence.new(bytes)
          File.binwrite(File.join(evidence_dir, "receiver-#{slot.id}.bin"), bytes) rescue nil
        end
      end

      def update_trial_positions!(audit, pairs)
        pairs.each do |slot, io|
          info = audit.handles.find { |h| h.slot_id == slot.id && h.source == "replica" }
          next unless info
          info.position_after = (io.pos rescue nil)
        end
      end

      def dump_evidence!(result, evidence_dir, product_thread, err_threads, _paths)
        File.binwrite(File.join(evidence_dir, "product.bin"), result.product.bytes) rescue nil
        result.err_captures.each do |stage_id, evidence|
          File.binwrite(File.join(evidence_dir, "err-capture-#{stage_id}.bin"), evidence.bytes) rescue nil
        end
      end

      def kill_spawned!(spawned, result)
        spawned.each do |stage, pid|
          next if result.statuses.any? { |s| s.stage_id == stage.id && !s.timed_out }
          kill_pid(pid, result)
        end
      end

      def kill_pid(pid, result)
        begin
          Process.kill("TERM", pid)
          sleep 0.2
          Process.kill("KILL", pid) rescue nil
        rescue Errno::ESRCH
          nil
        rescue StandardError
          nil
        end
        Process.wait2(pid) rescue nil
      end
    end
  end
end
