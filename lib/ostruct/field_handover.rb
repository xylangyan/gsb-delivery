# frozen_string_literal: true
#
# = ostruct/field_handover.rb
#
# 批内字段交接（field handover）。
#
# 仓管页面从 OpenStruct 的下标读档，旧报表直接调用登记出来的属性。供方给的
# 原字段里，同一句话可能同时存在字符串键和符号键（同字异型），原字段还可能
# 与报表类自己定义的方法同名。本文件提供一个批处理入口，让同一个原字段在整
# 批所有实际接收类里共用一个已批准的名字，并对别名的发布、补行冲突、重新发
# 版和历史读口费用做统一记账。
#
# 设计要点：
#
# * 原字段以“键本身”作为身份，字符串键 +"grade"+ 与符号键 +:grade+ 是两个
#   不同的原字段；批准名统一为符号。所有取值都直读内部表，不会把字符串键折
#   叠成符号，也不会触发同名方法。
# * 一个批准名可以在出现范围互不相交的前提下供两个原字段共用；一旦补行让两
#   个原字段落到同一个接收实例上，即判定为冲突。
# * 与受保护的报表方法（子类/模块自己定义、字段无法覆盖的方法）同名的批准
#   名会被该 Ruby 方法阻挡。
# * 核验只做静态判定（属主、相交关系），绝不实际调用属性方法。因此像
#   Kernel#display 这种带 IO 副作用的内置方法即使与字段同名，也不会在核验
#   时被触发；Blockage 会单独标出 +side_effect+ 作为“不可调用核验”的警示，
#   但字段本身仍可经内部表安全读取。
# * 每次发布都是不可变快照；整批校验不通过时不会留下中间版本，旧版照常可读。
# * 费用按会受影响的历史读取口数量计算，与显示值是否一致无关。

require "set"

class OpenStruct
  # 批内字段交接的命名空间与入口。
  module FieldHandover
    # 交接批次不合法（冲突、阻挡或原子发布失败）时抛出。
    class Error < StandardError; end

    # 实际调用会产生副作用的内置方法。核验过程绝不调用这些方法；这里只做静
    # 态登记，避免核验时往标准输出写东西或改变进程状态。
    SIDE_EFFECT_METHODS = %i[
      display
      puts print printf p pp
      warn raise fail
      exit exit! abort
      system exec
    ].to_set.freeze

    EMPTY_SET = Set.new.freeze
    private_constant :EMPTY_SET

    # 一个已发布的不可变版本快照。
    #
    # +number+::         版本号，从 1 开始。
    # +name_to_sources+:: 批准名 => 该名共用的原字段键集合（互不相交）。
    # +source_to_name+::  原字段键 => 批准名（同一原字段全批共用一名）。
    # +order+::          原字段首次被批准的先后顺序，用于同价排序。
    Release = Struct.new(:number, :name_to_sources, :source_to_name, :order, keyword_init: true) do
      def name_for(source)
        source_to_name[source]
      end

      def sources_for(name)
        name_to_sources.fetch(name, EMPTY_SET)
      end
    end

    # 候选别名的阻挡情况。
    #
    # +candidate+::   候选批准名。
    # +methods+::     阻挡它的受保护 Ruby 方法（接收类 => 方法属主）。
    # +sources+::     与它在同一接收实例相交的原字段键。
    # +side_effect+:: 该名是否对应一个有副作用的内置方法（仅警示，不阻断）。
    Blockage = Struct.new(:candidate, :methods, :sources, :side_effect, keyword_init: true) do
      # 只有“受保护 Ruby 方法”或“相交原字段”才真正阻挡候选；副作用只表示
      # 该名不可经调用核验，字段读取仍走内部表，因此不算阻断。
      def blocked?
        !methods.empty? || !sources.empty?
      end

      def reasons
        list = methods.map { |klass, owner| [:method, klass, owner] }
        list.concat(sources.map { |source| [:source, source] })
        list << [:side_effect] if side_effect
        list
      end
    end

    # 建一个交接批次。+receivers+ 是本批所有实际接收类（普通 OpenStruct 或其
    # 子类）。同一原字段会在这些类之间共用同一个批准名。
    def initialize(receivers:)
      @receiver_classes = Array(receivers).map do |klass|
        unless klass.is_a?(Class) && klass <= OpenStruct
          raise Error, "receiver must be an OpenStruct subclass: #{klass.inspect}"
        end
        klass
      end.to_set
      @instances = []
      @releases = []
      # 原字段 => 出现过的接收实例集合。
      @occurrences = Hash.new { |hash, key| hash[key] = Set.new }
      # 原字段 => 首次批准序号（批准先后）。
      @approval_sequence = {}
      @next_sequence = 0
      # 历史读取口：每条为 { row:, kind:, name:, source:, release: }。
      @read_points = []
    end

    # 纳入一批待装/已发行的行。同一原字段出现在哪些实例上由此记账；补行进
    # 来后再次调用即可让原本不相交的范围变得相交。已纳入的行若又补了字段，
    # 再次 take 也会把新字段记账。nil 值字段同样占位置。
    def take(*rows)
      rows.flatten.each do |row|
        unless row.is_a?(OpenStruct)
          raise Error, "only OpenStruct rows can be received: #{row.inspect}"
        end
        unless receiver_of?(row.class)
          raise Error, "class #{row.class} is not a registered receiver"
        end
        @instances << row unless @instances.include?(row)
        row.send(:table!).each_key do |source|
          @occurrences[source] << row
        end
      end
      self
    end

    # 当前已经纳入批次的全部行（含后续补行）。
    attr_reader :instances

    # 已发布版本列表，最早发布的在前。
    attr_reader :releases

    # 历史读取口记账记录。
    attr_reader :read_points

    # 发布第一版交接方案。+mapping+ 为 原字段键 => 批准名。
    def publish!(mapping)
      release!(mapping)
    end

    # 按工单给出的替代名重新发布一版。版本号递增；整批不合法时抛错且不留下
    # 中间版本，旧版保持可读。
    def republish!(mapping)
      if @releases.empty?
        raise Error, "cannot republish before the first release"
      end
      release!(mapping)
    end

    def current_release
      @releases.last
    end

    # 按版本号或快照取回某次发布。
    def release(number_or_snapshot)
      return number_or_snapshot if number_or_snapshot.is_a?(Release)
      @releases.find { |release| release.number == number_or_snapshot } or
        raise Error, "no release #{number_or_snapshot.inspect}"
    end

    # 新版入口：按（指定版本的）批准名取回值。批准名若由多个不相交原字段共
    # 用，则在本行实际存在的那个原字段上取值；直读内部表，字符串键与符号键
    # 不会被折叠，也不会调用同名报表方法。+release+ 可传版本号回看旧版。
    def read(row, name, release: current_release)
      snapshot = resolve_release(release)
      sources = snapshot.sources_for(name.to_sym)
      source = sources.find { |key| row.send(:table!).key?(key) }
      @read_points << { row: row, kind: :approved, name: name.to_sym,
                        source: source, release: snapshot.number }
      return nil if source.nil?
      row.send(:table!)[source]
    end

    # 旧版入口：按下标/原字段键直接取值并记一笔历史读口。不经过批准名，因此
    # 后续重命名别名不会影响这些读口；nil 也照常返回并占住读取位置。
    def legacy_read(row, source)
      @read_points << { row: row, kind: :legacy, name: nil,
                        source: source, release: current_release&.number }
      row.send(:table!)[source]
    end

    # 候选批准名在当前批次上的阻挡情况。+sources+ 为该名打算接管的原字段，
    # 默认为当前版本中已绑定到该名的原字段。始终返回 Blockage；核验只做静态
    # 判定，不会实际调用任何方法。
    def blockage_for(candidate, sources: nil)
      name = candidate.to_sym
      methods = {}
      @receiver_classes.each do |klass|
        owner = protected_method_owner(klass, name)
        methods[klass] = owner if owner
      end
      planned = sources || current_release&.sources_for(name) || EMPTY_SET
      Blockage.new(
        candidate: name,
        methods: methods,
        sources: intersecting_sources(planned),
        side_effect: SIDE_EFFECT_METHODS.include?(name),
      )
    end

    # 重新规划：+alternatives+ 为 原字段 => 工单给出的候选别名数组。补行让原
    # 本共用一名的两个原字段相交后，需要按原字段各自改名，故以原字段为槽位。
    # 每个槽位在可行候选里挑费用最小的；费用相同按原字段批准先后处理，槽位内
    # 再按工单列出顺序取先。返回 Hash：
    # +:selections+ 每个原字段选用的别名、费用与阻挡情况；
    # +:blocked+    所有被原字段相交或受保护 Ruby 方法挡住的候选；
    # +:mapping+    在当前版本上覆盖选用别名后的完整 原字段=>批准名 映射，可
    #               直接交给 republish! 做原子重发。
    def replan(alternatives)
      raise Error, "no release has been published yet" if current_release.nil?
      selections = {}
      blocked = []

      ordered_sources(alternatives.keys).each do |source|
        ranked = alternatives.fetch(source).each_with_index.map do |candidate, index|
          name = candidate.to_sym
          planned = (current_release.sources_for(name) + [source]).uniq
          blockage = blockage_for(name, sources: planned)
          entry = { source: source, name: name, cost: rename_cost(source),
                    blockage: blockage, index: index }
          blocked << entry if blockage.blocked?
          entry
        end

        feasible = ranked.reject { |entry| entry[:blockage].blocked? }
        if feasible.empty?
          raise Error, "no feasible replacement for #{source.inspect}"
        end

        selections[source] = feasible.min_by do |entry|
          [entry[:cost], entry[:index], entry[:name]]
        end
      end

      mapping = current_release.source_to_name.dup
      selections.each { |source, entry| mapping[source] = entry[:name] }
      { selections: selections, blocked: blocked, mapping: mapping }
    end

    # 给某个原字段换别名会受影响的历史读取口数量：只统计走批准名、且实际取回
    # 该原字段的读口。旧下标读口绑定原字段本身，不随别名变化而受影响。费用
    # 与显示值是否一致无关。
    def rename_cost(source)
      @read_points.count do |point|
        point[:kind] == :approved && point[:source] == source
      end
    end

    # 原字段首次被批准的序号，用作同价时的先后依据。
    def approval_rank(source)
      @approval_sequence.fetch(source) do
        raise Error, "source #{source.inspect} has never been approved"
      end
    end

    private

    def receiver_of?(klass)
      @receiver_classes.any? { |receiver| klass <= receiver }
    end

    # 原字段按首次批准序号排序，落实“费用同价按批准先后”。
    def ordered_sources(sources)
      sources.uniq.sort_by { |source| @approval_sequence.fetch(source, @next_sequence) }
    end

    # 原子发布：先在临时结构上跑完整校验，全部通过才落盘成新快照。
    def release!(mapping)
      source_to_name = {}
      name_to_sources = Hash.new { |hash, key| hash[key] = Set.new }

      mapping.each do |source, approved|
        name = approved.to_sym
        source_to_name[source] = name
        name_to_sources[name] << source
      end

      name_to_sources.each do |name, sources|
        verify_disjoint!(name, sources)
        verify_no_method_clash!(name)
      end

      snapshot = Release.new(
        number: @releases.size + 1,
        name_to_sources: deep_freeze_sets(name_to_sources),
        source_to_name: source_to_name.dup.freeze,
        order: sources_in_approval_order(source_to_name.keys).freeze,
      )
      snapshot.freeze
      source_to_name.each_key do |source|
        @approval_sequence[source] ||= @next_sequence
        @next_sequence += 1
      end
      @releases << snapshot
      snapshot
    end

    def verify_disjoint!(name, sources)
      clash = intersecting_sources(sources)
      unless clash.empty?
        raise Error,
              "name #{name.inspect} cannot serve #{sources.to_a.inspect}: " \
              "they meet in the same receiver instance (#{clash.to_a.inspect})"
      end
    end

    def verify_no_method_clash!(name)
      @receiver_classes.each do |klass|
        owner = protected_method_owner(klass, name)
        if owner
          raise Error,
                "name #{name.inspect} is blocked by Ruby method #{owner}##{name} on #{klass}"
        end
      end
    end

    # 若 name 在某接收类上是受保护方法（子类/模块自定义、无法被字段覆盖），
    # 返回其属主；否则返回 nil。纯静态判定，不调用方法。
    def protected_method_owner(klass, name)
      probe = klass.allocate
      return nil unless probe.respond_to?(name, true)
      return nil unless probe.send(:is_method_protected!, name)
      probe.send(:method!, name).owner
    end

    # 一组原字段里，在任一接收实例上与同组其它原字段相交的成员。
    def intersecting_sources(sources)
      clashes = Set.new
      sources.to_a.combination(2) do |left, right|
        unless (@occurrences[left] & @occurrences[right]).empty?
          clashes << left << right
        end
      end
      clashes
    end

    def resolve_release(snapshot)
      raise Error, "no release has been published yet" if snapshot.nil?
      snapshot.is_a?(Release) ? snapshot : release(snapshot)
    end

    def sources_in_approval_order(sources)
      sources.sort_by { |source| @approval_sequence.fetch(source, @next_sequence) }
    end

    def deep_freeze_sets(name_to_sources)
      name_to_sources.transform_values { |set| set.dup.freeze }.freeze
    end

    # 实际承载一批交接记账的对象。
    class Batch
      include FieldHandover
    end
  end

  # 批内字段交接入口：登记本批所有实际接收类，返回一个可逐版发布的批次。
  #
  #   batch = OpenStruct.field_handover(receivers: [OpenStruct, DepotRow])
  #   batch.take(row1, row2).publish!("grade" => :level, :grade => :grade_mark)
  #
  def self.field_handover(receivers:)
    FieldHandover::Batch.new(receivers: receivers)
  end
end
