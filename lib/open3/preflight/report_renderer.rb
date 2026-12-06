# frozen_string_literal: true

require_relative "types"

module Open3
  module Preflight
    # Renders a {Report} as the on-call release preflight text report. The
    # JSON report (Report#to_h) is the machine-readable contract; this text
    # report makes the handle identities, shared write positions, statuses and
    # raw bytes directly inspectable.
    class ReportRenderer
      SEP = "=" * 78
      THIN = "-" * 78

      def initialize(report)
        @r = report
        @lines = []
      end

      def render
        header
        pipeline_overview
        receiver_identity
        candidate_table
        candidate_evidence
        chosen_config
        sign_off
        @lines.join("\n") + "\n"
      end

      private

      def puts(line = "")
        @lines << line
      end

      def hget(h, *keys)
        keys.each do |key|
          return h[key] if h.is_a?(Hash) && h.key?(key)
          sym = key.to_sym
          return h[sym] if h.is_a?(Hash) && h.key?(sym)
        end
        nil
      end

      def header
        puts SEP
        puts " Open3 三段流水线 · 本机发布预检报告（值班签署用）"
        puts SEP
        puts "场景          : #{@r.scenario_name}"
        puts "生成时间(UTC)  : #{@r.generated_at}"
        puts "Ruby          : #{@r.ruby_version} (#{@r.platform})"
        puts "工具版本      : open3-preflight #{@r.tool_version}"
        puts "沙箱工作目录  : #{@r.workdir}"
        puts "试运行边界    : #{hget(@r.safety, :note)}"
        paths = hget(@r.safety, :formal_receiver_paths) || []
        if paths.any?
          puts "给定正式接收件: #{paths.join(", ")}"
          puts "正式件处理    : 仅只读核识句柄（fd/stat/位置探针后还原）；引擎未以写模式打开、未截断"
        end
        puts
      end

      def pipeline_overview
        puts "一、流水线（顺序固定：取料 → 整列 → 封包）"
        puts THIN
        @r.stages.each_with_index do |stage, i|
          arrow = i.zero? ? "入口" : "↓ 管道正文"
          puts format("  %d. %-4s %-6s %s", i + 1, stage["label"], stage["id"], arrow)
          puts "     固定合成子命令: #{stage["command"].map(&:inspect).join(" ")}"
        end
        puts "  成品口径: 只收集第三段（封包 pack）的标准输出；每段诊断（stderr）各归自己的接收件。"
        puts
      end

      def receiver_identity
        puts "二、实际句柄与共享写入位置核识（按真实句柄，不按路径集合画图）"
        puts THIN
        handles = @r.given_handles || []
        if handles.empty?
          puts "  （场景未提供活动预开句柄；各候选试用副本句柄见第四节证据。）"
        else
          puts format("  %-14s %-9s %-5s %-17s %-7s %s",
                      "接收件", "来源", "fd", "dev:inode", "pos", "路径 / 拓扑判定")
          classifications = @r.identity[:classifications] || []
          handles.each do |h|
            cls = classifications.find { |c| c[:slot] == h.slot_id && c[:source] == h.source }
            verdict = cls ? cls[:topology] : (h.sharing || "")
            puts format("  %-14s %-9s %-5s %-17s %-7s %s | %s",
                        h.slot_id, h.source, h.fileno, h.inode_group,
                        h.position, h.path, verdict)
          end
          puts
          groups = @r.identity[:position_groups] || []
          shared = groups.select { |g| g.size > 1 }
          if shared.any?
            puts "  共用写入位置组（dup 共用同一打开文件描述与偏移）:"
            shared.each { |g| puts "    - #{g.join(" == ")}" }
          else
            puts "  共用写入位置组: 无（各活动句柄写入位置互不共享）"
          end
          inode_groups = @r.identity[:inode_groups] || {}
          same_inode = inode_groups.select { |_ino, slots| slots.size > 1 }
          if same_inode.any?
            puts "  同一文件身份（dev:inode）的句柄组:"
            same_inode.each { |ino, slots| puts "    - #{ino}: #{slots.join(", ")}" }
          end
          puts "  判据: dup 句柄 fd 号不同但 seek 探针显示偏移联动 → 共用位置；"
          puts "        独立 open 同一路径 inode 相同但偏移不联动 → 独立定位、写入互相覆盖丢字；"
          puts "        内容相同但 dev:inode 不同 → 不同文件身份，是两件独立接收件。"
        end
        puts
      end

      def candidate_table
        puts "三、候选配置与费用（全部实测；费用为各变更费用之和）"
        puts THIN
        puts format("  %-22s %-5s %-8s %s", "候选", "费用", "结论", "失效分类")
        @r.results.each do |result|
          c = result.candidate
          verdict = result.pass? ? "通过" : "拒绝"
          codes = result.reject_codes.any? ? result.reject_codes.join(",") : "-"
          puts format("  %-22s %-5d %-8s %s", c.id, c.cost, verdict, codes)
          puts "      #{c.label}"
        end
        puts
      end

      def candidate_evidence
        puts "四、各候选的真实 Open3 实测证据"
        puts THIN
        @r.results.each do |result|
          c = result.candidate
          puts
          puts "▼ [#{c.id}] 费用 #{c.cost} — #{c.label}  =>  #{result.pass? ? "通过" : "拒绝"}"
          c.changes.each do |ch|
            fee = hget(ch, :fee)
            id = hget(ch, :id)
            desc = hget(ch, :description)
            puts "    变更费用 #{fee}: #{id} — #{desc}"
          end
          c.redirect_plan_h.each do |scope, spec|
            next if scope == "retain_parent_write_end"
            rendered = spec.is_a?(Hash) ? spec.inspect : spec.to_s
            puts "    重定向 #{scope}: #{rendered}"
          end
          if c.retain_parent_write_end
            puts "    接线策略: 父进程保留一份多留的管道写端（EOF 饥饿试验）"
          end

          if result.native_spawn_error
            ns = result.native_spawn_error
            puts "    原生 spawn: #{hget(ns, :error_class)}: #{hget(ns, :message)}（阶段 #{hget(ns, :stage)}）"
          end

          result.findings.each do |f|
            puts "    ✗ [#{f.code}] #{f.message}"
          end

          key_events = result.fd_events.select { |e| e =~ /KEPT|closed parent|EOF watchdog|corrective|rejected|spawned/ }
          key_events.first(16).each { |e| puts "    fd事件: #{e}" }

          if result.statuses.any?
            puts "    关闭父端并回收后的各段退出状态:"
            result.statuses.each do |s|
              state = if s.timed_out then "TIMEOUT-KILLED"
                      elsif s.success then "exit #{s.exitstatus}"
                      else "exit #{s.exitstatus} signal=#{s.signaled}（#{s.detail}）"
                      end
              puts format("      - %-6s %-4s pid=%-7s %s", s.stage_id, s.label, s.pid, state)
            end
          end

          if result.product.length > 0
            puts "    成品端口字节(#{result.product.length}B): #{result.product.inspect_bytes}"
            ByteFormat.hex_dump(result.product.bytes).lines.first(3).each { |l| puts "      hex: #{l}" }
          else
            puts "    成品端口字节: <空>（spawn 被拒或流水线未产出）"
          end

          result.receiver_bytes.each do |slot, ev|
            puts "    接收件 #{slot} 落盘原字节(#{ev.length}B): #{ev.inspect_bytes}"
          end
          result.err_captures.each do |stage, ev|
            next if ev.length.zero?
            puts "    段 #{stage} 诊断捕获原字节(#{ev.length}B): #{ev.inspect_bytes}"
          end

          if result.trial_handles.any?
            puts "    试用副本实际句柄:"
            result.trial_handles.each do |h|
              puts format("      - slot=%-12s fd=%-4s inode=%-18s pos=%s after=%s %s",
                          h.slot_id, h.fileno, h.inode_group, h.position,
                          h.position_after, h.path)
            end
          end
        end
        puts
      end

      def chosen_config
        puts "五、选定配置：费用最低且通过真实 Open3 行为"
        puts THIN
        if @r.chosen.nil?
          puts "  没有任何候选通过全部核验，不予选定。"
          return
        end
        chosen_result = @r.chosen_result
        chosen = chosen_result.candidate
        puts "  选中候选 : #{chosen.id}（费用 #{chosen.cost}）— #{chosen.label}"
        puts "  通过依据 : 原生 spawn 接受；各段退出 0；最后一段在父端关闭后正常收到 EOF；"
        puts "             成品与期望字节逐字节一致；三段诊断原字节各自落入文件身份互异的接收件；"
        puts "             无 dup 共位、无同文件独立定位覆盖、无重定向环、无 EOF 饥饿。"
        puts
        puts "  关闭父进程多余管道写端后，各段退出状态:"
        chosen_result.statuses.each do |s|
          puts format("    - %-6s %-4s pid=%-7s exit=%s success=%s",
                      s.stage_id, s.label, s.pid, s.exitstatus, s.success)
        end
        puts
        puts "  成品（第三段 stdout）原字节:"
        puts "    #{chosen_result.product.inspect_bytes}"
        ByteFormat.hex_dump(chosen_result.product.bytes).lines.each { |l| puts "    #{l}" }
        puts
        puts "  各段诊断原字节（各自接收件）:"
        @r.stages.each do |stage|
          spec = chosen.redirects_for(stage["id"])[:err]
          slot = spec.is_a?(ReceiverBinding) ? spec.slot_id : spec.is_a?(ReceiverSlot) ? spec.id : nil
          ev = slot ? chosen_result.receiver_bytes[slot] : chosen_result.err_captures[stage["id"]]
          if ev
            puts "    - #{stage["id"]} (#{stage["label"]}) -> #{slot || "capture"}: #{ev.inspect_bytes}"
            ByteFormat.hex_dump(ev.bytes).lines.each { |l| puts "      #{l}" }
          else
            puts "    - #{stage["id"]}: <无诊断字节>"
          end
        end
        puts
        puts "  选定配置的接收件共享写入位置: 无（三个 slot 分属三个 dev:inode，位置组各自独立）。"
        puts "  试用证据目录: #{chosen_result.run_dir}/evidence（product.bin 与 receiver-*.bin）。"
        puts
      end

      def sign_off
        puts SEP
        if @r.signed
          puts " 签署结论: ✅ 准予本机发布预检签署 —— 已选最低费用通过配置 #{@r.chosen}。"
          puts " 提示: 正式发布应在真实营业接收件上按独立文件/追加方式复验；本次试运行未触碰营业文件与外部地址。"
        else
          puts " 签署结论: ❌ 不予签署 —— 所有候选均未通过真实 Open3 核验；"
          puts "           预检失败过程中未截断任何给定正式接收件，请按第四节失效分类整改后重跑。"
        end
        puts SEP
      end
    end
  end
end
