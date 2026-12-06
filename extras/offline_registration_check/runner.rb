#!/usr/bin/env ruby
# frozen_string_literal: true

# 子进程执行器：按一份登记配置搭建 Zeitwerk loader，执行一个核对阶段，把
# 实际常量证据（实际常量、源文件、固定版本标记、卸载归属）以 JSON 写到
# stdout。每个阶段都在可复跑的本地子进程里运行，夹具目录由编排方每次运行
# 重新生成，本脚本自身无副作用。
#
# 用法:
#   ruby -I <repo>/lib runner.rb '<config json>'
#
# config 键:
#   fixtures          夹具根目录（绝对路径）
#   scenario          "external"（Dock::Codecs 由已启动的外部规则文件提供）
#                     或 "implicit"（由候选根隐式建立）
#   stage             "first"（首轮取用）| "eager"（整组 eager_load）|
#                     "reload"（受控换版后 unload/reload）
#   order             首轮取用的常量路径序列
#   mode              "candidate" | "live"（live 规则的当前配置）
#   swap              reload 阶段是否执行受控文件换版
#   supplementary_dir 补充根相对路径或 null
#   collapse          是否 collapse candidate/main/codecs
#   ignore_check      是否 ignore candidate/main/codecs/check.rb
#   adopt_external    是否把可信外部目录登记为候选根（仅 external 场景）

require "json"
require "fileutils"
require "zeitwerk"

config   = JSON.parse(ARGV.fetch(0))
fixtures = File.expand_path(config.fetch("fixtures"))
scenario = config.fetch("scenario")
stage    = config.fetch("stage")
order    = config.fetch("order")
mode     = config.fetch("mode")

#: (String?) -> String?
def rel(fixtures, abspath)
  abspath&.delete_prefix("#{fixtures}/")
end

#: (String) -> String
def abspath(fixtures, rel_path)
  File.join(fixtures, rel_path)
end

# 可信启动规则：Dock 根命名空间始终由外部启动文件提供。
require abspath(fixtures, "rules/boot/dock.rb")

adopt_external = config.fetch("adopt_external")
if scenario == "external" && !adopt_external
  # 已启动的外部规则文件：Dock::Codecs 成为预先存在的显式命名空间。
  require abspath(fixtures, "rules/external/dock/codecs.rb")
end

loader = Zeitwerk::Loader.new
loader.enable_reloading

if mode == "live"
  # live 规则的当前配置：只登记旧根 spare。
  loader.push_dir(abspath(fixtures, "candidate/spare"), namespace: Dock)
else
  # 以顺序登记的根模块：新根 main 优先，补充根居中，旧根 spare 在后。
  loader.push_dir(abspath(fixtures, "candidate/main"), namespace: Dock)
  if (supplementary_dir = config["supplementary_dir"])
    loader.push_dir(abspath(fixtures, supplementary_dir), namespace: Dock)
  end
  loader.push_dir(abspath(fixtures, "candidate/spare"), namespace: Dock)

  loader.collapse(abspath(fixtures, "candidate/main/codecs")) if config.fetch("collapse")
  loader.ignore(abspath(fixtures, "candidate/main/codecs/check.rb")) if config.fetch("ignore_check")

  if adopt_external && scenario == "external"
    # 不启动外部规则文件，改把可信外部目录登记为候选根。
    loader.push_dir(abspath(fixtures, "rules/external"))
  end
end

loader.setup

#: (String) -> Hash
def fetch_cpath(fixtures, cpath)
  object = Object.const_get(cpath)
  parent_path, _, cname = cpath.rpartition("::")
  parent = Object.const_get(parent_path)

  evidence = {
    "defined" => true,
    "source" => rel(fixtures, parent.const_source_location(cname.to_sym)&.first),
    "object_id" => object.object_id
  }
  if object.is_a?(Module)
    evidence["version"] = object.const_get(:VERSION, false) if object.const_defined?(:VERSION, false)
    if object.const_defined?(:OWNER, false)
      evidence["owner"] = object.const_get(:OWNER, false)
      evidence["owner_source"] = rel(fixtures, object.const_source_location(:OWNER)&.first)
    end
    if object.const_defined?(:EXTERNAL_RULE, false)
      evidence["external_rule"] = object.const_get(:EXTERNAL_RULE, false)
    end
  end
  evidence
rescue NameError => error
  { "defined" => false, "error" => error.message }
end

#: () -> Array[String]
def rule_names
  names = Dock.constants(false).map { "Dock::#{_1}" }
  if Dock.const_defined?(:Codecs, false)
    codecs = Dock.const_get(:Codecs, false)
    if codecs.is_a?(Module)
      codecs.constants(false).each do |cname|
        next if cname == :OWNER || cname == :EXTERNAL_RULE
        names << "Dock::Codecs::#{cname}"
      end
    end
  end
  names.sort
end

#: (Array[String]) -> Hash
def harvest(loader, fixtures, order)
  cpaths = {}
  order.each do |cpath|
    cpaths[cpath] = fetch_cpath(fixtures, cpath)
  end
  {
    "cpaths" => cpaths,
    "rule_names" => rule_names,
    "unloadable_cpaths" => loader.unloadable_cpaths.sort,
    "shadowed_files" => loader.__shadowed_files.map { rel(fixtures, _1) }.sort
  }
end

evidence =
  case stage
  when "first"
    harvest(loader, fixtures, order)
  when "eager"
    eager_error = nil
    begin
      loader.eager_load
    rescue StandardError => error
      eager_error = "#{error.class}: #{error.message.gsub("#{fixtures}/", "")}"
    end
    harvest(loader, fixtures, order).merge!(
      "eager_error" => eager_error,
      "all_expected_cpaths" => loader.all_expected_cpaths.transform_keys { rel(fixtures, _1) }
    )
  when "reload"
    before = harvest(loader, fixtures, order)
    if config.fetch("swap")
      FileUtils.cp(
        abspath(fixtures, "swap/bin_v2.rb"),
        abspath(fixtures, "candidate/main/codecs/bin.rb")
      )
    end
    loader.reload
    { "before" => before, "after" => harvest(loader, fixtures, order) }
  else
    abort "unknown stage: #{stage}"
  end

puts JSON.generate({ "stage" => stage, "scenario" => scenario, "mode" => mode, "evidence" => evidence })
