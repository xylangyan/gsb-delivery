# frozen_string_literal: true

require "fileutils"
require "rbconfig"
require_relative "scenario"

# The built-in acceptance scenario for the three-stage line described in the
# release preflight brief:
#
#   取料 (fetch) -> 整列 (align) -> 封包 (pack)
#
# The third stage's stdout is the only finished product. Each stage's stderr
# has its own receiver. The catalog contains the exact cheap-but-wrong
# configurations the acceptance must distinguish, plus the cheapest
# configuration that passes real Open3 behaviour.
module Open3
  module Preflight
    module DefaultScenario
      SUPPORT_DIR = File.expand_path("../../../preflight/support", __dir__)
      SEED_CONTENT = "IDENTICAL-RECEIVER-SEED-CONTENT-0001\n".b

      module_function

      def support_script(name)
        File.join(SUPPORT_DIR, name)
      end

      def ruby_executable
        ENV["OPEN3_PREFLIGHT_RUBY"] || RbConfig.ruby
      end

      def stage_command(role)
        [ruby_executable, support_script("port_stage.rb"), role]
      end

      # Builds the narrative scenario. +workdir+ is the sandbox root the engine
      # will use for trial replicas and run evidence; +formal_root+ is where
      # the "given" formal receiver pieces are staged (the scenario fixture
      # owns these handles; the engine never writes to them).
      def build(workdir: nil, formal_root: nil)
        workdir ||= File.join(Dir.tmpdir, "open3-preflight-default-#{Process.pid}")
        FileUtils.mkdir_p(workdir)
        formal_root ||= File.join(workdir, "formal")
        FileUtils.mkdir_p(formal_root)

        markers_path = support_script("markers.rb")
        require markers_path
        markers = Open3::Preflight::PortMarkers

        fetch_path = File.join(formal_root, "recv_fetch.err")
        align_path = File.join(formal_root, "recv_align.err")
        pack_path = File.join(formal_root, "recv_pack.err")
        File.binwrite(fetch_path, SEED_CONTENT)
        File.binwrite(align_path, SEED_CONTENT)
        File.binwrite(pack_path, SEED_CONTENT)

        fetch_io = File.open(fetch_path, "r+")
        align_io = File.open(align_path, "r+")
        pack_io = File.open(pack_path, "r+")
        dup_align_io = fetch_io.dup
        indep_align_io = File.open(fetch_path, "r+")

        scenario = ScenarioDSL.build("GSB1109 三段 Open3 流水线本机发布预检") do
          timeout 8.0
          eof_timeout 1.2
          workdir workdir
          formal_root formal_root
          expected_product markers.clean_product
          diagnostic_markers markers.diagnostic_markers

          stage "fetch", label: "取料", command: DefaultScenario.stage_command("fetch"),
                expected_diagnostic: markers.diagnostic_bytes("fetch")
          stage "align", label: "整列", command: DefaultScenario.stage_command("align"),
                expected_diagnostic: markers.diagnostic_bytes("align")
          stage "pack", label: "封包", command: DefaultScenario.stage_command("pack"),
                expected_diagnostic: markers.diagnostic_bytes("pack")

          receiver "fetch_err", label: "甲·取料诊断接收件", formal_path: fetch_path,
                   seed: SEED_CONTENT, io: fetch_io, topology: :distinct
          receiver "align_err", label: "乙·整列诊断接收件（独立文件身份）", formal_path: align_path,
                   seed: SEED_CONTENT, io: align_io, topology: :distinct
          receiver "pack_err", label: "封包诊断接收件", formal_path: pack_path,
                   seed: SEED_CONTENT, io: pack_io, topology: :distinct
          receiver "align_dup", label: "乙变体A·整列诊断（与甲共用写入位置的 dup）",
                   formal_path: fetch_path, seed: SEED_CONTENT, io: dup_align_io,
                   topology: :dup_shared, dup_of: "fetch_err"
          receiver "align_indep", label: "乙变体B·整列诊断（同文件但独立定位的预开句柄）",
                   formal_path: fetch_path, seed: SEED_CONTENT, io: indep_align_io,
                   topology: :same_file_independent, same_path_as: "fetch_err", mode: "r+"

          candidate "jia-leak", cost: 1,
                    label: "甲：取料 err 跟随本段实际 out（[:child, :out]）",
                    changes: [{ id: "change-fetch-err-follows-own-out", fee: 1,
                               description: "把取料段 stderr 重定向到本段 stdout 的实际管道端口" }] do |c|
            c.err "fetch", [:child, :out]
            c.err "align", c.recv("align_err")
            c.err "pack", c.recv("pack_err")
          end

          candidate "eof-retain", cost: 1,
                    label: "接线省钱项：父进程多留一份喂给封包段的管道写端",
                    changes: [{ id: "change-launcher-keeps-extra-write-end", fee: 1,
                               description: "启动器 spawn 后不关闭父进程持有的 hop1 写端副本" }],
                    retain_parent_write_end: true do |c|
            c.err "fetch", c.recv("fetch_err")
            c.err "align", c.recv("align_err")
            c.err "pack", c.recv("pack_err")
          end

          candidate "yi-dup", cost: 2,
                    label: "乙A：整列诊断写到与甲共用位置的 dup 句柄",
                    changes: [{ id: "change-align-err-via-shared-dup", fee: 2,
                               description: "整列诊断使用取料接收件的 dup（同一打开文件描述与偏移）" }] do |c|
            c.err "fetch", c.recv("fetch_err")
            c.err "align", c.recv("align_dup")
            c.err "pack", c.recv("pack_err")
          end

          candidate "yi-independent", cost: 2,
                    label: "乙B：整列诊断使用同文件但独立定位的预开句柄",
                    changes: [{ id: "change-align-err-via-independent-open", fee: 2,
                               description: "对取料同一文件另行独立 open，偏移互不共享" }] do |c|
            c.err "fetch", c.recv("fetch_err")
            c.err "align", c.recv("align_indep")
            c.err "pack", c.recv("pack_err")
          end

          candidate "global-err-follows-out", cost: 2,
                    label: "全局项：所有段的 err 都跟随各自实际 out",
                    changes: [{ id: "change-global-err-child-out", fee: 2,
                               description: "全局重定向 err => [:child, :out]，无各段覆盖" }] do |c|
            c.global :err, [:child, :out]
          end

          candidate "cycle-swap", cost: 3,
                    label: "环项：封包段 :out 与 :err 经 [:child,*] 互相指向对方",
                    changes: [{ id: "change-pack-out-err-swap-cycle", fee: 3,
                               description: "out => [:child, :err] 且 err => [:child, :out]，形成原生 spawn 拒绝的环" }] do |c|
            c.err "fetch", c.recv("fetch_err")
            c.err "align", c.recv("align_err")
            c.out "pack", [:child, :err]
            c.err "pack", [:child, :out]
          end

          candidate "correct-isolated", cost: 6,
                    label: "签署项：三段诊断各归文件身份互异的接收件，父端及时关闭",
                    changes: [
                      { id: "change-isolated-receiver-set", fee: 3,
                        description: "为三段准备内容可相同但文件身份（dev:inode）互异的独立接收件" },
                      { id: "change-fetch-err-own-receiver", fee: 1,
                        description: "取料诊断写入取料自己的接收件" },
                      { id: "change-align-err-own-receiver", fee: 1,
                        description: "整列诊断写入整列自己的接收件" },
                      { id: "change-pack-err-own-receiver", fee: 1,
                        description: "封包诊断写入封包自己的接收件；spawn 后关闭父进程全部多余管道端" }
                    ] do |c|
            c.err "fetch", c.recv("fetch_err")
            c.err "align", c.recv("align_err")
            c.err "pack", c.recv("pack_err")
          end
        end

        scenario.instance_variable_set(:@formal_ios, [fetch_io, align_io, pack_io, dup_align_io, indep_align_io])
        scenario
      end

      def close_formal_handles!(scenario)
        ios = scenario.instance_variable_get(:@formal_ios) || []
        ios.each { |io| io.close rescue nil }
      end
    end
  end
end
