# encoding: utf-8

module Gsb60098
  # 验收只针对“登记路线及其允许的已解析默认对象”。这里集中装载题目给出的
  # 三个批准默认对象（全部用原库解析并 resolve）：
  #   base        D0：整站基线默认，含 north.route.early / north.levels.wet / east.route.early
  #   narrow_east D1：仅把东区默认收窄为 east.route={}，不为 east 添加原没有的值
  #   levels_wet2    ：另一个工位摘 north.levels 后接的 { wet = 2 }
  class DefaultObjects
    attr_reader :base, :narrow_east, :levels_wet2, :sources

    def self.from_data_dir(data_dir = Gsb60098::DATA_DIR)
      new(
        File.read(File.join(data_dir, "defaults_base.hocon")),
        File.read(File.join(data_dir, "defaults_narrow_east.hocon")),
        File.read(File.join(data_dir, "levels_wet2.hocon"))
      )
    end

    def initialize(base_hocon, narrow_east_hocon, levels_wet2_hocon)
      @sources = {
        base: base_hocon,
        narrow_east: narrow_east_hocon,
        levels_wet2: levels_wet2_hocon
      }
      @base = Gsb60098.parse_hocon_resolved(base_hocon)
      @narrow_east = Gsb60098.parse_hocon_resolved(narrow_east_hocon)
      @levels_wet2 = Gsb60098.parse_hocon_resolved(levels_wet2_hocon)
    end

    # 默认对象内容指纹，供合并效果复用缓存区分不同批准默认。
    def fingerprint(config)
      require "digest"
      Digest::SHA256.hexdigest(JSON.generate(config.root.unwrapped))[0, 12]
    end
  end
end
