# encoding: utf-8
require "json"

module Gsb60098
  # 一条审批附表条目：有费用，可点名一组对象实际路径。
  # 条目不可拆分——一旦选用，组内每条路径都要装上阻挡后备标记。
  class ApprovalEntry
    attr_reader :id, :cost, :paths, :note

    def initialize(id, cost, path_sources, note = nil)
      @id = id.to_s
      @cost = cost.to_i
      @paths = Array(path_sources).map { |source| ActualPath.parse(source) }.freeze
      @note = note
      raise ArgumentError, "approval entry #{@id} has no paths" if @paths.empty?
    end

    def path_keys
      @paths.map(&:key)
    end

    def to_h
      { "id" => @id, "cost" => @cost, "paths" => @paths.map(&:source), "note" => @note }.compact
    end
  end

  # 整张审批附表（档口可开的条目集合，由站点审批给出）。
  class ApprovalTable
    attr_reader :entries

    def initialize(entries)
      @entries = entries.freeze
      @by_id = {}
      @entries.each do |entry|
        raise ArgumentError, "duplicate approval entry id #{entry.id}" if @by_id.key?(entry.id)
        @by_id[entry.id] = entry
      end
    end

    def self.from_json_file(path)
      data = JSON.parse(File.read(path))
      new(data.map { |row| ApprovalEntry.new(row["id"], row["cost"], row["paths"], row["note"]) })
    end

    def [](id)
      @by_id[id.to_s]
    end

    def ids
      @entries.map(&:id)
    end

    def cost_of(ids)
      ids.sum { |id| self[id].cost }
    end

    # 所有条目子集（规划空间），按子集大小升序。
    def subsets
      ids = self.ids
      (0..ids.length).flat_map { |n| ids.combination(n).to_a }
    end

    # 选用若干条目后，需要加阻挡标记的全部实际路径（组的并集，去重）。
    def marker_paths(ids)
      seen = {}
      result = []
      ids.each do |id|
        self[id].paths.each do |path|
          next if seen[path.key]
          seen[path.key] = true
          result << path
        end
      end
      result
    end

    # 标记集合的稳定签名：不同条目组合只要落到同一组实际路径，
    # 其重建出的阻挡配置就相同，规划时可复用已证合并效果。
    def marker_signature(ids)
      marker_paths(ids).map(&:key).sort
    end
  end
end
