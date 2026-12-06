# frozen_string_literal: true

require_relative "types"
require_relative "graph"

module Open3
  module Preflight
    # Applies the acceptance oracle to one candidate's real run:
    #   * native spawn rejection / child-port cycles;
    #   * the 甲 failure: a stage err following its own stdout port, which
    #     puts diagnostic bytes into the downstream pipeline body/product;
    #   * the 乙 identity failures: dup-shared write position vs two
    #     independently opened handles on one inode (overwrite/loss);
    #   * EOF starvation when the parent retains an extra pipe write end;
    #   * exact product and per-receiver raw diagnostic bytes;
    #   * stage exit statuses.
    class Verifier
      def initialize(scenario, given_audit = nil)
        @scenario = scenario
        @given_audit = given_audit
      end

      def verify(result)
        check_run_error(result)
        check_native_spawn(result)
        check_static_graph(result)
        check_eof(result)
        check_identity(result)
        check_statuses(result)
        check_product_bytes(result)
        check_diagnostic_bytes(result)
        result
      end

      def check_run_error(result)
        return unless result.run_error
        error = result.run_error
        result.add_finding(
          "preflight_run_error", :reject,
          "预检执行候选时发生引擎错误，该候选不得签署：#{error[:error_class]}: #{error[:message]}",
          evidence: error
        )
      end

      def bound_slot_ids(candidate)
        ids = []
        @scenario.stages.each do |stage|
          candidate.redirects_for(stage.id).each_value do |spec|
            ids << spec.slot_id if spec.is_a?(ReceiverBinding)
            ids << spec.id if spec.is_a?(ReceiverSlot)
          end
        end
        ids.uniq
      end

      private

      def check_native_spawn(result)
        error = result.native_spawn_error
        return unless error
        if error[:message].to_s =~ /cyclic child fd redirection/i
          result.add_finding(
            "redirect_cycle", :reject,
            "原生 Process.spawn 拒绝了同段 :out/:err 互相跟随的环：#{error[:message]}",
            stage_id: error[:stage],
            evidence: { native_error: error }
          )
        else
          result.add_finding(
            "spawn_rejected", :reject,
            "原生 spawn 拒绝该重定向配置：#{error[:class]}: #{error[:message]}",
            stage_id: error[:stage],
            evidence: { native_error: error }
          )
        end
      end

      def check_static_graph(result)
        candidate = result.candidate
        @scenario.stages.each_with_index do |stage, index|
          effective = pipeline_placeholder_opts(index)
          candidate.redirects_for(stage.id).each do |port, spec|
            effective[port] = spec
          end
          analysis = RedirectGraph.analyze_stage(effective)

          if analysis[:cycle]
            graph_evidence = { graph: analysis_to_h(analysis), cycle_path: analysis[:cycle_path] }
            existing = result.findings.find { |f| f.code == "redirect_cycle" && f.stage_id == stage.id }
            if existing
              existing.evidence = (existing.evidence || {}).merge(graph_evidence)
            else
              result.add_finding(
                "redirect_cycle", :reject,
                "重定向图存在原生 spawn 会拒绝的环（#{analysis[:cycle_path]}）",
                stage_id: stage.id,
                evidence: graph_evidence
              )
            end
          end

          if analysis[:err_follows_own_out]
            result.add_finding(
              "err_follows_own_out", :reject,
              "第#{index + 1}段「#{stage.label}」的 :err 经 [:child, :out] 跟随本段实际 stdout 端口；" \
              "诊断字节会写入供下游读取的管道正文（甲类失效）",
              stage_id: stage.id,
              evidence: {
                graph: analysis_to_h(analysis),
                redirect: "err => [:child, :out]",
                downstream: index < @scenario.stages.length - 1 ? @scenario.stages[index + 1].label : "成品收集"
              }
            )
          end
        end
      end

      def check_eof(result)
        if result.timed_out && result.candidate.retain_parent_write_end
          result.add_finding(
            "eof_starvation", :reject,
            "最低费用候选的接线在父进程多留一份管道写端时，最后一段在关闭该写端前收不到 EOF，" \
            "看门狗超时；关闭多留写端后流水线才继续。该配置不能签署",
            evidence: {
              eof_reached: result.eof_reached,
              corrective_close: result.corrective_close,
              fd_events: result.fd_events.select { |e| e =~ /KEPT|EOF watchdog|corrective/ }
            }
          )
        elsif result.timed_out
          result.add_finding(
            "run_timeout", :reject,
            "试运行在超时内未完成（最后一段可能未收到 EOF 或子进程阻塞）",
            evidence: { eof_reached: result.eof_reached, fd_events: result.fd_events.last(10) }
          )
        end
      end

      def check_identity(result)
        ids = bound_slot_ids(result.candidate)
        return if ids.empty?
        audit = result.trial_audit
        if audit && audit.respond_to?(:findings_for_bindings)
          audit.findings_for_bindings(ids, source: :replica).each do |f|
            result.add_finding(f[:code], :reject, f[:message], evidence: f)
          end
        end
      end

      def check_statuses(result)
        result.statuses.each do |status|
          next if status.success
          next if status.success.nil? && !status.timed_out
          if status.timed_out
            result.add_finding("stage_timeout", :reject,
                               "段「#{status.label}」(pid=#{status.pid}) 超时未退出",
                               stage_id: status.stage_id, evidence: status.to_h)
          else
            result.add_finding("stage_nonzero_exit", :reject,
                               "段「#{status.label}」(pid=#{status.pid}) 退出状态异常：#{status.detail}",
                               stage_id: status.stage_id, evidence: status.to_h)
          end
        end
      end

      def check_product_bytes(result)
        expected = @scenario.expected_product
        actual = result.product.bytes

        markers = @scenario.diagnostic_markers || {}
        markers.each do |stage_id, marker|
          needle = marker.to_s.b
          next unless actual.include?(needle)
          offsets = []
          pos = 0
          while (idx = actual.index(needle, pos))
            offsets << idx
            pos = idx + needle.bytesize
          end
          stage = @scenario.stage(stage_id) rescue nil
          result.add_finding(
            "diagnostic_leak", :reject,
            "成品（第三段 stdout）中发现「#{stage&.label || stage_id}」的诊断原字节 " \
            "#{needle.inspect}（偏移 #{offsets.join(",")}）：诊断串入了供下游的正文",
            stage_id: stage_id,
            evidence: { marker_hex: needle.unpack1("H*"), offsets: offsets,
                        product: result.product.to_h }
          )
        end

        return if expected.nil?
        if actual != expected.b
          result.add_finding(
            "product_mismatch", :reject,
            "成品字节与干净流水线的期望成品不一致（期望 #{expected.bytesize} 字节，实得 #{actual.bytesize} 字节）",
            evidence: { expected: ByteEvidence.new(expected).to_h, actual: result.product.to_h }
          )
        end
      end

      def check_diagnostic_bytes(result)
        @scenario.stages.each do |stage|
          spec = result.candidate.redirects_for(stage.id)[:err]
          expected = stage.expected_diagnostic || (@scenario.diagnostic_markers || {})[stage.id]
          expected = expected.to_s.b if expected
          slot_id =
            case spec
            when ReceiverBinding then spec.slot_id
            when ReceiverSlot then spec.id
            end

          if slot_id && result.receiver_bytes.key?(slot_id)
            actual = result.receiver_bytes[slot_id].bytes
            if expected && actual != expected
              result.add_finding(
                "diagnostic_bytes_mismatch", :reject,
                "段「#{stage.label}」的诊断接收件 #{slot_id} 字节不符：" \
                "期望 #{expected.bytesize} 字节 #{expected.inspect}，" \
                "实得 #{actual.bytesize} 字节 #{actual.inspect}",
                stage_id: stage.id,
                evidence: {
                  slot: slot_id,
                  expected: ByteEvidence.new(expected).to_h,
                  actual: result.receiver_bytes[slot_id].to_h
                }
              )
            end
          elsif !slot_id && result.err_captures.key?(stage.id) && expected
            captured = result.err_captures[stage.id].bytes
            if captured != expected && !child_port_err?(spec)
              result.add_finding(
                "diagnostic_capture_mismatch", :reject,
                "段「#{stage.label}」的诊断捕获字节不符：期望 #{expected.inspect}，实得 #{captured.inspect}",
                stage_id: stage.id,
                evidence: { expected: ByteEvidence.new(expected).to_h,
                            actual: result.err_captures[stage.id].to_h }
              )
            end
          end
        end
      end

      def child_port_err?(spec)
        RedirectGraph.child_port_ref(spec) == :out || RedirectGraph.child_port_ref(spec) == :err
      end

      def pipeline_placeholder_opts(index)
        case index
        when 0 then { in: :pipeline_first_in, out: :pipeline_hop0_write, err: nil }
        when 1 then { in: :pipeline_hop0_read, out: :pipeline_hop1_write, err: nil }
        else { in: :pipeline_hop1_read, out: :pipeline_product_write, err: nil }
        end
      end

      def analysis_to_h(analysis)
        {
          edges: analysis[:edges].transform_keys(&:to_s).transform_values(&:to_s),
          refs: analysis[:refs].transform_keys(&:to_s).transform_values(&:to_s),
          cycle: analysis[:cycle]&.map(&:to_s),
          cycle_path: analysis[:cycle_path],
          err_follows_own_out: analysis[:err_follows_own_out]
        }
      end
    end
  end
end
