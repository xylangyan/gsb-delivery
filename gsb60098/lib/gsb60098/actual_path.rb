# encoding: utf-8

module Gsb60098
  # 一条“对象实际路径”。路径字符串按原库 HOCON 路径语法解析，因此：
  #   "north.levels"      -> ["north", "levels"]  两级对象 north 下的 levels
  #   '"north.levels"'    -> ["north.levels"]     名字里带点的字面键（单元素）
  # 两者按各自实际路径参与匹配，绝不靠简单 split(".") 混淆。
  class ActualPath
    attr_reader :source, :elements

    def self.parse(source)
      path = Hocon::Impl::Path.new_path(source.to_s)
      elements = []
      cursor = path
      while cursor
        elements << cursor.first
        cursor = cursor.remainder
      end
      new(source.to_s, elements)
    end

    def self.from_elements(elements)
      new(elements.join("."), elements.dup)
    end

    def initialize(source, elements)
      @source = source
      @elements = elements.freeze
    end

    # 内部去重/缓存键：用 \0 连接，避免 ["a","b.c"] 与 ["a.b","c"] 撞键。
    def key
      @elements.join("\0")
    end

    # 用原库把元素序列还原成规范 HOCON 路径文本（带特殊字符会自动加引号）。
    def rendered
      Hocon::Impl::Path.from_string_list(@elements).render
    end
    alias render rendered

    def length
      @elements.length
    end

    def ==(other)
      other.is_a?(ActualPath) && @elements == other.elements
    end
    alias eql? ==

    def hash
      @elements.hash
    end

    # other 是否是 self 的前缀（含相等）。例如 ["north"] 是 ["north","levels"] 的前缀。
    def prefix_of?(other)
      return false unless other.is_a?(ActualPath) && other.length >= length
      @elements.each_with_index { |element, index| return false if element != other.elements[index] }
      true
    end

    def inspect
      "#<Gsb60098::ActualPath #{rendered}>"
    end

    def to_s
      rendered
    end
  end
end
