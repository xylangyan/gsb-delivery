# encoding: utf-8
require "json"

module Gsb60098
  # 只收 JSON 的旧档：
  #   - json_text / plain_hash 是报表端“普通 JSON 原样读键值”的同一份数据；
  #   - config 是用原库按 JSON 语法解析出的 Config（起机端重建用）；
  #   - native_station 是原站 HOCON 解析+解析后的配置，保留 null 重复写
  #     在原库中产生的 ignores_fallbacks 阻挡标记，作为验收神谕。
  #
  # 附表只通过 with_fallbacks_ignored 改变对象的合并行为，
  # 不写入、不删除、不改写任何 JSON 字段或值。
  class JsonArchive
    attr_reader :json_text, :plain_hash, :config, :station_hocon, :native_station

    def self.from_data_dir(data_dir = Gsb60098::DATA_DIR)
      json_text = File.read(File.join(data_dir, "archive.json"))
      hocon_text = File.read(File.join(data_dir, "station.hocon"))
      native = Gsb60098.parse_hocon_resolved(hocon_text)
      new(json_text, hocon_text, native)
    end

    def self.from_station_hocon(hocon_text)
      native = Gsb60098.parse_hocon_resolved(hocon_text)
      json_text = Gsb60098.concise_json(native)
      new(json_text, hocon_text, native)
    end

    def initialize(json_text, station_hocon = nil, native_station = nil)
      @json_text = json_text
      @plain_hash = JSON.parse(json_text)
      @config = Gsb60098.parse_json(json_text)
      @station_hocon = station_hocon
      @native_station = native_station
    end

    # 用原库普通 JSON 导出再与存档 JSON 比对，确认旧档就是“已展开 HOCON”
    # 的原库 JSON 导出（键值一致；顺序由库的排序渲染决定，故按解析后哈希比）。
    def export_matches_archive?
      return true if @native_station.nil?
      exported = JSON.parse(Gsb60098.concise_json(@native_station))
      exported == @plain_hash
    end

    # 在 JSON 配置树的每个指定“对象实际路径”上，把该对象换成带
    # ignores_fallbacks=true 标记的副本（原库 SimpleConfigObject 的原生阻挡位），
    # 其余字段与值原样保留。返回新的 SimpleConfig。
    def with_blocking(marker_paths)
      root = @config.root
      marker_paths.each do |actual_path|
        path = Hocon::Impl::Path.from_string_list(actual_path.elements)
        target = root.peek_path(path)
        unless target.is_a?(Hocon::Impl::SimpleConfigObject)
          raise ArgumentError,
                "附表路径 #{actual_path.rendered}（#{actual_path.elements.inspect}）" \
                "在 JSON 旧档中不是对象实际路径"
        end
        marked_target = target.with_fallbacks_ignored
        root = root.with_value(path, marked_target)
      end
      Hocon::Impl::SimpleConfig.new(root)
    end

    def with_entries(table, entry_ids)
      with_blocking(table.marker_paths(entry_ids))
    end

    # 导出当前（可能已加阻挡标记的）配置的标记位快照：
    # 实际路径键 => 该对象是否带 ignores_fallbacks。
    def blocking_flags(config = @config)
      flags = {}
      walk_objects(config.root, [], flags)
      flags
    end

    private

    def walk_objects(object, prefix, flags)
      object.each do |key, value|
        next unless value.is_a?(Hocon::Impl::SimpleConfigObject)
        path_elements = prefix + [key]
        flags[ActualPath.from_elements(path_elements).key] = value.ignores_fallbacks?
        walk_objects(value, path_elements, flags)
      end
    end
  end
end
