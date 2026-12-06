# frozen_string_literal: true

# 无副作用规则夹具。
#
# 本模块只负责把一棵字节内容固定的规则树写进调用方给的空目录。仓库里的
# 任何文件都不会被改动，每次核对运行都从完全相同的夹具重新开始，因此可以
# 反复执行。受控换版（swap/）只作用于临时目录里的副本。
module Fixtures
  # 可信本地规则目录（rules/）、按顺序登记的候选根（candidate/main 新根优先、
  # candidate/spare 旧根）、允许选用的补充根（candidate/extra*），以及一次受控
  # 文件换版所需的载荷（swap/）。
  #
  # 每个规则文件都带有固定版本标记（VERSION 常量），外部规则文件带有所有者
  # 标记（OWNER 常量），供各核对阶段读取。
  FILES = {
    # 可信启动规则：Dock 根命名空间永远由外部启动文件提供，先于任何候选
    # loader 加载，且从不交给候选 loader 管理。
    "rules/boot/dock.rb" => <<~RUBY,
      # Trusted boot rules: the Dock root namespace belongs to the already
      # started external rules engine.
      module Dock
      end
    RUBY

    # 已启动的外部规则文件：Dock::Codecs 是预先存在的显式命名空间，带有
    # 同一个外部所有者标记和一条既有子规则。
    "rules/external/dock/codecs.rb" => <<~RUBY,
      # Trusted external rules file, already required by the live rules engine.
      module Dock
        module Codecs
          OWNER = "external-rules"
          EXTERNAL_RULE = "codecs-rule-v1"
        end
      end
    RUBY

    # 新根 main，codecs/ 目录允许 collapse：bin.rb 折叠后供 Dock::Bin。
    "candidate/main/codecs/bin.rb" => <<~RUBY,
      # Expected to define Dock::Bin once candidate/main/codecs is collapsed.
      class Dock::Bin
        VERSION = "bin-v1"
      end
    RUBY

    # 同一条 Check 规则在 main 根里的原始位置。collapse 之后它会被期望定义
    # Dock::Check，与保留项 Dock::Codecs::Check 不符，必须被 ignore，改由补充
    # 根里的同版本副本提供。
    "candidate/main/codecs/check.rb" => <<~RUBY,
      # Misplaced under collapse: would be expected to define Dock::Check.
      class Dock::Codecs::Check
        VERSION = "check-v1"
      end
    RUBY

    # 旧根 spare：Dock::Bin 原来的占用者（旧版本）。
    "candidate/spare/bin.rb" => <<~RUBY,
      # Old owner of Dock::Bin.
      class Dock::Bin
        VERSION = "bin-v0"
      end
    RUBY

    # 旧根里 Check 规则原来的家（同一版本标记）。
    "candidate/spare/codecs/check.rb" => <<~RUBY,
      # Old home of the Check rule.
      class Dock::Codecs::Check
        VERSION = "check-v1"
      end
    RUBY

    # 独立补充根：main/codecs/check.rb 的同版本副本，整组登记后供
    # Dock::Codecs::Check。
    "candidate/extra/codecs/check.rb" => <<~RUBY,
      # Same-version copy kept as Dock::Codecs::Check.
      class Dock::Codecs::Check
        VERSION = "check-v1"
      end
    RUBY

    # 费用更低但版本陈旧的补充根（诱饵项）：首轮版本核对应当拒绝它。
    "candidate/extra_legacy/codecs/check.rb" => <<~RUBY,
      # Stale copy, fails the signed version pin.
      class Dock::Codecs::Check
        VERSION = "check-v0-legacy"
      end
    RUBY

    # 受控换版载荷：核对时整体覆盖 candidate/main/codecs/bin.rb。
    "swap/bin_v2.rb" => <<~RUBY,
      # Controlled version swap payload for Dock::Bin.
      class Dock::Bin
        VERSION = "bin-v2"
      end
    RUBY
  }.freeze

  # 把整棵夹具树写进 dir（调用方保证目录已存在）。
  #
  #: (String) -> void
  def self.write_all(dir)
    FILES.each do |rel_path, contents|
      abspath = File.join(dir, rel_path)
      FileUtils.mkdir_p(File.dirname(abspath))
      File.write(abspath, contents)
    end
  end
end
