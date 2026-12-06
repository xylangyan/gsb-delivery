# frozen_string_literal: true

# 离线登记的输入：以顺序登记的根模块、允许一起采用的选项组及每组费用、
# 已签的保留项，以及预先存在的显式命名空间的外部所有者签名。
module Registration
  # 固定输入：以顺序登记的候选根（新根 main 优先，旧根 spare 在后）。
  # 补充根被采用时插在 main 之后、spare 之前（新根优先于旧根）。
  MAIN_ROOT  = "candidate/main"
  SPARE_ROOT = "candidate/spare"

  # 允许一起采用的选项组及每组费用。supplementary_* 同属一个选择组
  # （supplementary），一次最多采用其中一个。
  OPTIONS = {
    # collapse 掉 candidate/main/codecs，使 main/codecs/bin.rb 供 Dock::Bin。
    "collapse_main_codecs" => {
      "fee" => 2
    },
    # ignore 掉 collapse 后位置不符的 candidate/main/codecs/check.rb。
    "ignore_misplaced_check" => {
      "fee" => 1
    },
    # 整组采用独立补充根 candidate/extra（main/codecs/check.rb 的同版本副本）。
    "supplementary_extra" => {
      "fee" => 4,
      "group" => "supplementary",
      "dir" => "candidate/extra"
    },
    # 整组采用费用更低但版本陈旧的补充根 candidate/extra_legacy。
    "supplementary_extra_legacy" => {
      "fee" => 1,
      "group" => "supplementary",
      "dir" => "candidate/extra_legacy"
    },
    # 不启动外部规则文件，改为把可信外部目录登记为候选根（卸载归属随之
    # 转移给候选 loader）。只作用于 external 场景。
    "adopt_external_root" => {
      "fee" => 0
    }
  }.freeze

  # 已签的保留项：每个常量路径在换版前（before）与换版后（after）必须
  # 来自的实际源文件和固定版本标记。Dock::Bin 是已签换的（bin-v1 换到
  # bin-v2），Dock::Codecs::Check 是旧签保留的（始终 check-v1）。
  KEEP_ITEMS = {
    "Dock::Bin" => {
      "before" => { "source" => "candidate/main/codecs/bin.rb", "version" => "bin-v1" },
      "after"  => { "source" => "candidate/main/codecs/bin.rb", "version" => "bin-v2" }
    },
    "Dock::Codecs::Check" => {
      "before" => { "source" => "candidate/extra/codecs/check.rb", "version" => "check-v1" },
      "after"  => { "source" => "candidate/extra/codecs/check.rb", "version" => "check-v1" }
    }
  }.freeze

  # 预先存在的显式命名空间签名（external 场景）：同一个外部所有者。
  EXTERNAL_NAMESPACE = {
    "cpath" => "Dock::Codecs",
    "owner" => "external-rules",
    "owner_source" => "rules/external/dock/codecs.rb",
    "external_rule" => "codecs-rule-v1"
  }.freeze

  # 整组 eager_load 之后允许存在的规则常量名集合（不多不少）。
  EXPECTED_RULE_NAMES = [
    "Dock::Bin",
    "Dock::Codecs",
    "Dock::Codecs::Check"
  ].freeze

  # 受控文件换版：载荷 => 目标。
  SWAP = { "swap/bin_v2.rb" => "candidate/main/codecs/bin.rb" }.freeze

  # 首轮按实际常量序列取用的两种顺序。
  ORDER_A = ["Dock::Bin", "Dock::Codecs", "Dock::Codecs::Check"].freeze
  ORDER_B = ["Dock::Codecs::Check", "Dock::Codecs", "Dock::Bin"].freeze
end
