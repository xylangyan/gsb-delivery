# encoding: utf-8
#
# GSB1109-PERSONAL-60098
#
# 旧档只收 JSON：采集站把“已展开”的 HOCON 用原库普通 JSON 导出落到
# gsb60098/data/archive.json；报表端按普通 JSON 原样读键值。起机端用同一份
# JSON 加一张审批附表（approval_entries.json）恢复原 HOCON 对象的
# “阻挡后备合并”（SimpleConfigObject#ignores_fallbacks 标记）行为。
#
# 本文件是入口加载器；所有合并/取值/路径解析都直接调用仓库内原 hocon 库，
# 不重新实现合并语义。

require "json"

# 无论从仓库根 `ruby gsb60098/run.rb` 还是 rspec -Ilib 运行，都能找到原库。
$LOAD_PATH.unshift(File.expand_path("../../lib", __dir__)) unless $LOAD_PATH.include?(File.expand_path("../../lib", __dir__))

require "hocon/config_factory"

module Gsb60098
  # 本加载器位于 gsb60098/lib/gsb60098.rb，__dir__ 是 gsb60098/lib，
  # 上一级即解决方案根目录 gsb60098/（data/ 与 result.json 所在）。
  ROOT = File.expand_path("..", __dir__)
  DATA_DIR = File.join(ROOT, "data")

  module_function

  def data_path(name)
    File.join(DATA_DIR, name)
  end

  def parse_hocon(text)
    Hocon::ConfigFactory.parse_string(text)
  end

  def parse_hocon_resolved(text)
    parse_hocon(text).resolve(Hocon::ConfigResolveOptions.defaults)
  end

  def parse_json(text)
    Hocon::ConfigFactory.parse_string(
      text,
      Hocon::ConfigParseOptions.defaults.set_syntax(Hocon::ConfigSyntax::JSON)
    )
  end

  def concise_json(config_value_or_config)
    root = config_value_or_config.respond_to?(:root) ? config_value_or_config.root : config_value_or_config
    root.render(Hocon::ConfigRenderOptions.concise)
  end
end

require_relative "gsb60098/actual_path"
require_relative "gsb60098/approval_table"
require_relative "gsb60098/json_archive"
require_relative "gsb60098/default_objects"
require_relative "gsb60098/routes"
require_relative "gsb60098/scenario"
require_relative "gsb60098/planner"
require_relative "gsb60098/diagnostics"
require_relative "gsb60098/report"
