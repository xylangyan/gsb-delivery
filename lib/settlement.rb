# Make Ruby's own bundled gems (e.g. `matrix`, `csv`) resolvable even when
# the host process restricts GEM_HOME/GEM_PATH to a task-local gem home. In a
# normal RubyGems environment these directories are already on the load path
# and the include guard makes this a no-op.
ruby_gem_dir = File.join(
  RbConfig::CONFIG['prefix'], 'lib', 'ruby', 'gems', RbConfig::CONFIG['ruby_version']
)
Dir.glob(File.join(ruby_gem_dir, 'gems', '*', 'lib')).each do |lib_path|
  $LOAD_PATH << lib_path unless $LOAD_PATH.include?(lib_path)
end

require 'daru'

# Settlement migration ledger for monthly-close data.
#
# The domain modelled here:
#
# * Monthly-close data is held as small Daru tables whose row index is a
#   {Daru::CategoricalIndex} built from store/product keys. Every partition
#   (one store table, one daily sheet or one archive) assigns product short
#   codes in its own namespace, so short code +5 can mean an ambient product
#   `S` in the east store and a chilled product `T` in the west store.
# * An approved category crosswalk maps the old store category trees onto a
#   new tree. Several old store categories are allowed to merge into one new
#   class (both `east/0` and `west/0` map to `X`), while product identity is
#   always resolved through the partition-local dictionary.
# * Evidence arrives as local dictionaries, approved crosswalks, full
#   drill-down rows, daily category-only totals and subtotal-only archive
#   entries. The ledger publishes each amount at the finest grain that the
#   evidence actually supports and parks unsupported remainders at the
#   common self-consistent parent. Proportional imputation across products is
#   never performed.
# * Signed subtotals are restored from immutable archive records that name
#   the original partitions which participated in the statistics run; the
#   restored value is never recomputed from the current tables.
# * Overlapping subtotals that would double-count a remainder are detected
#   before ledger construction; the conflict report names the contradictory
#   partitions and the smallest verifiable scope.
module Settlement
  VERSION = '1.0.0'.freeze

  # Code / line resolution states. The three code states that must stay
  # distinguishable are `missing_code` (the row carries no short code),
  # `unissued_code` (the row carries a code the old dictionary never issued)
  # and `business_empty` (an explicit, signed/declared fact that business was
  # genuinely empty).
  STATUS_RESOLVED       = :resolved
  STATUS_MISSING_CODE   = :missing_code
  STATUS_UNISSUED_CODE  = :unissued_code
  STATUS_BUSINESS_EMPTY = :business_empty
  STATUS_SIGNED         = :signed_subtotal
  STATUS_REPORTED       = :reported_total
  STATUS_RESIDUAL       = :residual
  STATUS_UNMAPPED       = :unmapped_category

  GRAIN_PRODUCT     = :product
  GRAIN_SUBCATEGORY = :subcategory
  GRAIN_CATEGORY    = :category
  GRAIN_SCOPE       = :scope

  ROLE_DETAIL         = :detail
  ROLE_SIGNED_CHILD   = :signed_child
  ROLE_REPORTED_TOTAL = :reported_total
  ROLE_RESIDUAL       = :residual
  ROLE_EMPTY_FACT     = :empty_fact

  SOURCE_DETAIL   = :detail
  SOURCE_DAILY    = :daily_total
  SOURCE_SUBTOTAL = :signed_subtotal
  SOURCE_ARCHIVE  = :archive
  SOURCE_EMPTY    = :empty_declaration

  # Small helpers for indifferent hash access and category path normalisation.
  module Helpers
    module_function

    def fetch(row, key)
      return nil unless row.is_a?(Hash)
      return row[key] if row.key?(key)
      string_key = key.to_s
      return row[string_key] if row.key?(string_key)
      symbol_key = string_key.to_sym
      return row[symbol_key] if row.key?(symbol_key)
      nil
    end

    def value_or(row, key, default)
      value = fetch(row, key)
      value.nil? ? default : value
    end

    def category_key(value)
      return nil if value.nil?
      value.to_s
    end

    def normalize_path(path)
      Array(path).compact.map { |part| category_key(part) }
    end

    def blank_code?(code)
      code.nil? || (code.respond_to?(:to_s) && code.to_s.strip.empty?)
    end

    def integer_quantity(value)
      return 0 if value.nil?
      value.is_a?(Numeric) ? value.to_i : value.to_s.strip.to_i
    end
  end

  # Raised when an archive id is unknown to the registry.
  class ArchiveNotFound < StandardError; end

  # One entry of a partition-local product dictionary: short code plus the
  # canonical product identity it denotes inside that partition.
  class DictionaryEntry
    attr_reader :code, :product, :name, :temperature, :attributes

    def initialize(code:, product:, name: nil, temperature: nil, **attributes)
      @code = code
      @product = product.to_s
      @name = name
      @temperature = temperature
      @attributes = attributes
    end

    def ambient?
      %i[ambient 常温].include?(@temperature) || @temperature.to_s == 'ambient' || @temperature.to_s == '常温'
    end

    def chilled?
      %i[chilled cold 冷藏].include?(@temperature) || %w[chilled cold 冷藏].include?(@temperature.to_s)
    end

    def temperature_label
      return '常温' if ambient?
      return '冷藏' if chilled?
      @temperature&.to_s
    end

    def to_h
      { code: @code, product: @product, name: @name,
        temperature: @temperature, temperature_label: temperature_label }
        .merge(@attributes)
    end
  end

  # Result of resolving one row's short code against a local dictionary.
  class CodeResolution
    attr_reader :status, :code, :entry

    def initialize(status, code, entry)
      @status = status
      @code = code
      @entry = entry
    end

    def resolved?
      @status == STATUS_RESOLVED
    end

    def missing_code?
      @status == STATUS_MISSING_CODE
    end

    def unissued_code?
      @status == STATUS_UNISSUED_CODE
    end

    def business_empty?
      @status == STATUS_BUSINESS_EMPTY
    end

    def product
      @entry&.product
    end
  end

  # Partition-scoped local dictionary. The same numeric code may be registered
  # differently in every partition; lookups never fall back to a global map.
  class CodeDictionary
    attr_reader :partition_id, :entries

    def initialize(partition_id: nil, entries: {})
      @partition_id = partition_id.nil? ? nil : partition_id.to_s
      @entries = {}
      entries.each { |code, spec| register(code, spec) }
    end

    def register(code, spec)
      entry = spec.is_a?(DictionaryEntry) ? spec : build_entry(code, spec)
      @entries[code] = entry
      @entries[code.to_s] = entry unless code.is_a?(String)
      if code.is_a?(Numeric) || code.to_s.match?(/\A-?\d+\z/)
        @entries[code.to_i] = entry
      end
      entry
    end

    def find_entry(code)
      return nil if Helpers.blank_code?(code)
      @entries[code] ||
        @entries[code.to_s] ||
        (code.respond_to?(:to_i) ? @entries[code.to_i] : nil)
    end

    def issued?(code)
      !find_entry(code).nil?
    end

    def resolve(code)
      if Helpers.blank_code?(code)
        return CodeResolution.new(STATUS_MISSING_CODE, code, nil)
      end

      entry = find_entry(code)
      return CodeResolution.new(STATUS_UNISSUED_CODE, code, nil) if entry.nil?

      CodeResolution.new(STATUS_RESOLVED, code, entry)
    end

    def to_h
      @entries.values.uniq.each_with_object({}) { |entry, acc| acc[entry.code] = entry.to_h }
    end

    private

    def build_entry(code, spec)
      if spec.is_a?(Hash)
        known_keys = %i[product product_code name temperature]
        extra_attributes = spec.each_with_object({}) do |(key, value), attributes|
          attributes[key.to_sym] = value unless known_keys.include?(key.to_sym)
        end
        DictionaryEntry.new(
          code: code,
          product: Helpers.value_or(spec, :product, Helpers.value_or(spec, :product_code, code.to_s)),
          name: Helpers.fetch(spec, :name),
          temperature: Helpers.fetch(spec, :temperature),
          **extra_attributes
        )
      else
        DictionaryEntry.new(code: code, product: spec.to_s)
      end
    end
  end

  # The new category tree (new classification). Nodes may declare a parent so
  # the ledger can name the common self-consistent parent of a remainder.
  class NewCategoryTree
    attr_reader :nodes

    def initialize(nodes: {})
      @nodes = {}
      nodes.each { |node_id, spec| add_node(node_id, spec) }
    end

    def add_node(node_id, spec = {})
      spec = { name: spec } if spec.is_a?(String) || spec.is_a?(Symbol)
      @nodes[node_id.to_s] = {
        id: node_id.to_s,
        parent: Helpers.fetch(spec, :parent)&.to_s,
        name: Helpers.value_or(spec, :name, node_id.to_s)
      }
    end

    def exists?(node_id)
      @nodes.key?(node_id.to_s)
    end

    def parent(node_id)
      @nodes[node_id.to_s]&.fetch(:parent, nil)
    end

    def ancestors(node_id)
      result = []
      current = parent(node_id)
      seen = {}
      while current && !seen[current]
        seen[current] = true
        result << current
        current = parent(current)
      end
      result
    end

    # Root-to-leaf path for a node id.
    def path_for(node_id)
      [node_id.to_s] + ancestors(node_id)
    end

    def common_ancestor(node_ids)
      paths = node_ids.map { |node_id| path_for(node_id) }.reject(&:empty?)
      return nil if paths.empty?
      shortest = paths.min_by(&:length)
      common = []
      shortest.each_with_index do |node, index|
        break unless paths.all? { |path| path[index] == node }
        common << node
      end
      common.last
    end
  end

  # One approved old->new category rule. `scope` is the namespace of the old
  # classification (typically the store id), which is what makes two stores
  # both having old class `0` two distinct source keys.
  class CategoryMapping
    attr_reader :scope, :old_path, :new_path, :approved, :approver,
                :approved_at, :version, :note

    def initialize(scope:, old_path:, new_path:, approved: true, approver: nil,
                   approved_at: nil, version: 1, note: nil)
      @scope = scope.to_s
      @old_path = Helpers.normalize_path(old_path)
      @new_path = Array(new_path).map(&:to_s)
      @approved = approved
      @approver = approver
      @approved_at = approved_at
      @version = version
      @note = note
    end

    def old_key
      @old_path.join('/')
    end

    def matches?(scope, path)
      @scope == scope.to_s && @old_path == Helpers.normalize_path(path)
    end

    def to_h
      { scope: @scope, old_path: @old_path, new_path: @new_path, approved: @approved,
        approver: @approver, approved_at: @approved_at, version: @version, note: @note }
    end
  end

  # Result of a successful crosswalk lookup, including any unmatched suffix of
  # the old path that is carried forward under the mapped prefix.
  class MappingResult
    attr_reader :rule, :new_path

    def initialize(rule, new_path)
      @rule = rule
      @new_path = new_path
    end

    def new_category
      @new_path.first
    end
  end

  # Approved category crosswalk with longest-prefix lookup and rule conflicts.
  class CategoryCrosswalk
    attr_reader :rules

    def initialize(rules = [])
      @rules = []
      rules.each { |rule| add(rule) }
    end

    def add(rule)
      rule = CategoryMapping.new(**rule) if rule.is_a?(Hash)
      @rules << rule
      rule
    end

    def approved_rules
      @rules.select(&:approved)
    end

    # Maps an old namespaced path to the new tree. Returns nil when no
    # approved rule covers it.
    def map(scope:, old_path:)
      path = Helpers.normalize_path(old_path)
      candidates = approved_rules.select do |rule|
        rule.scope == scope.to_s && path.first(rule.old_path.length) == rule.old_path
      end
      return nil if candidates.empty?

      best = candidates.max_by { |rule| rule.old_path.length }
      mapped = best.new_path + path[best.old_path.length..]
      MappingResult.new(best, mapped)
    end

    def map!(scope:, old_path:)
      mapping = map(scope: scope, old_path: old_path)
      raise ArgumentError, "No approved category mapping for #{scope.inspect}/#{Helpers.normalize_path(old_path).inspect}" if mapping.nil?
      mapping
    end

    # Same scoped old key approved to different new paths.
    def conflicts
      @rules.select(&:approved)
            .group_by { |rule| [rule.scope, rule.old_key] }
            .values
            .select { |group| group.map(&:new_path).uniq.size > 1 }
            .map { |group| group.first }
    end
  end

  # A source partition: one store monthly table, one daily category sheet, one
  # signed subcategory sheet, or any independent slice with its own code
  # namespace. Wraps the raw rows in a Daru DataFrame indexed by a categorical
  # store/product key.
  class Partition
    include Helpers

    attr_reader :id, :namespace, :store, :period, :date, :kind, :signed,
                :approver, :dictionary, :rows, :empty_declarations,
                :participating_partition_ids, :metadata

    def initialize(id:, rows: [], dictionary: nil, namespace: nil, store: nil,
                   period: nil, date: nil, kind: :detail, signed: nil,
                   approver: nil, empty_declarations: [],
                   participating_partition_ids: nil, **metadata)
      @id = id.to_s
      @namespace = (namespace || store || id).to_s
      @store = store || @namespace
      @period = period
      @date = date
      @kind = kind.to_sym
      @signed = signed
      @approver = approver
      @dictionary = dictionary || CodeDictionary.new(partition_id: @id)
      @rows = rows.map { |row| normalize_record(row) }
      @empty_declarations = empty_declarations.map { |declaration| normalize_record(declaration) }
      @participating_partition_ids =
        Array(participating_partition_ids || [@id]).map(&:to_s)
      @metadata = metadata
      @table = nil
    end

    def time_key
      @date || @period
    end

    def detail?
      @kind == :detail
    end

    def signed_sheet?
      @kind == :subtotals && @signed == true
    end

    # Daru small table with a Daru::CategoricalIndex on [store, short code].
    # The original Daru index/filter interfaces read these raw records.
    def table
      @table ||= build_table
    end

    def code_rows(code)
      table.where(table[:short_code].eq(code))
    end

    # Raw quantity sum for one top-level old category (the original account).
    def class_quantity(old_category)
      target = Helpers.category_key(old_category)
      @rows.sum do |row|
        Helpers.category_key(row[:old_category]) == target ? Helpers.integer_quantity(row[:quantity]) : 0
      end
    end

    # Original-ledger accounts: top-level old category totals, including
    # explicit empty declarations so zero-business scopes reconcile too.
    def reconciliation_accounts
      accounts = {}
      @rows.each do |row|
        next if row[:old_category].nil?
        key = Helpers.category_key(row[:old_category])
        accounts[key] = (accounts[key] || 0) + Helpers.integer_quantity(row[:quantity])
      end
      @empty_declarations.each do |declaration|
        next if declaration[:old_category].nil?
        key = Helpers.category_key(declaration[:old_category])
        accounts[key] = (accounts[key] || 0) + Helpers.integer_quantity(declaration[:quantity])
      end
      accounts.map do |old_category, quantity|
        { namespace: @namespace, store: @store, period: @period, date: @date,
          time_key: time_key, old_path: [old_category], old_category: old_category,
          quantity: quantity, source_partition_id: @id }
      end
    end

    private

    def normalize_record(record)
      {
        ref: Helpers.value_or(record, :ref, Helpers.fetch(record, :source_ref)),
        old_category: Helpers.fetch(record, :old_category) || Helpers.fetch(record, :category),
        old_subcategory: Helpers.fetch(record, :old_subcategory) || Helpers.fetch(record, :subcategory),
        short_code: Helpers.fetch(record, :short_code) ||
                    Helpers.fetch(record, :code) ||
                    Helpers.fetch(record, :product_code),
        quantity: Helpers.integer_quantity(Helpers.fetch(record, :quantity) || Helpers.fetch(record, :qty)),
        empty: Helpers.fetch(record, :empty),
        note: Helpers.fetch(record, :note)
      }
    end

    def build_table
      index = Daru::CategoricalIndex.new(
        @rows.map { |row| [@store.to_s, row[:short_code]] }
      )
      Daru::DataFrame.new(
        {
          ref: @rows.map { |row| row[:ref] },
          store: @rows.map { @store.to_s },
          namespace: @rows.map { @namespace.to_s },
          old_category: @rows.map { |row| row[:old_category] },
          old_subcategory: @rows.map { |row| row[:old_subcategory] },
          short_code: @rows.map { |row| row[:short_code] },
          quantity: @rows.map { |row| row[:quantity] }
        },
        order: %i[ref store namespace old_category old_subcategory short_code quantity],
        index: index
      )
    end
  end

  # An immutable subtotal-only archive entry (归档条) with the provenance of
  # the original partitions that participated in the approved statistics run.
  class ArchiveEntry
    attr_reader :id, :namespace, :period, :date, :title, :approved, :signed,
                :approver, :archived_at, :participating_partition_ids,
                :contributions, :lines, :metadata

    def initialize(id:, lines: [], namespace: nil, period: nil, date: nil,
                   title: nil, approved: true, signed: true, approver: nil,
                   archived_at: nil, participating_partition_ids: nil,
                   contributions: {}, **metadata)
      @id = id.to_s
      @namespace = (namespace || metadata[:store] || id).to_s
      @period = period
      @date = date
      @title = title
      @approved = approved
      @signed = signed
      @approver = approver
      @archived_at = archived_at
      @lines = lines.map { |line| normalize_archive_line(line) }
      @contributions = contributions.transform_keys(&:to_s).transform_values { |value| Helpers.integer_quantity(value) }
      @participating_partition_ids =
        Array(participating_partition_ids || @contributions.keys || [@id]).map(&:to_s)
      @metadata = metadata
    end

    def time_key
      @date || @period
    end

    def line_for(path)
      target = Helpers.normalize_path(path)
      @lines.find { |line| line[:old_path] == target }
    end

    def quantity_for(path)
      line = line_for(path)
      line ? line[:quantity] : 0
    end

    def provenance
      {
        archive_id: @id,
        title: @title,
        approved: @approved,
        signed: @signed,
        approver: @approver,
        archived_at: @archived_at,
        participating_partition_ids: @participating_partition_ids.dup,
        contributions: @contributions.dup
      }
    end

    private

    def normalize_archive_line(line)
      {
        old_path: Helpers.normalize_path(Helpers.fetch(line, :old_path) ||
                                          [Helpers.fetch(line, :old_category) || Helpers.fetch(line, :category),
                                           Helpers.fetch(line, :old_subcategory) || Helpers.fetch(line, :subcategory)]),
        quantity: Helpers.integer_quantity(Helpers.fetch(line, :quantity) || Helpers.fetch(line, :qty)),
        note: Helpers.fetch(line, :note)
      }
    end
  end

  # Registry of archived subtotals. Restoration returns the frozen archive
  # snapshot with its partition provenance; it never consults current tables.
  class ArchiveRegistry
    attr_reader :entries

    def initialize(entries = [])
      @entries = {}
      entries.each { |entry| add(entry) }
    end

    def add(entry)
      entry = ArchiveEntry.new(**entry) if entry.is_a?(Hash)
      @entries[entry.id] = entry
      entry
    end

    def get(id)
      @entries[id.to_s] || raise(ArchiveNotFound, "No archived subtotal with id #{id.inspect}")
    end

    def find(id)
      @entries[id.to_s]
    end

    def all
      @entries.values
    end

    def approved
      all.select(&:approved)
    end

    def for_namespace(namespace)
      all.select { |entry| entry.namespace == namespace.to_s }
    end

    def for_period(period)
      all.select { |entry| entry.period == period.to_s || entry.date == period.to_s }
    end

    # Restores an archived entry as a {RestoredSubtotal}.
    def restore(id)
      RestoredSubtotal.new(get(id))
    end

    def restore_quantity(id, path:)
      restore(id).quantity(path: path)
    end

    # Daru table of all approved archived subtotal lines, readable through the
    # standard Daru index/filter interfaces.
    def approved_frame
      rows = approved.flat_map do |entry|
        entry.lines.map do |line|
          {
            archive_id: entry.id,
            namespace: entry.namespace,
            period: entry.period,
            date: entry.date,
            title: entry.title,
            approver: entry.approver,
            old_path: line[:old_path].join('/'),
            quantity: line[:quantity],
            participating_partition_ids: entry.participating_partition_ids.join('|')
          }
        end
      end
      index = Daru::CategoricalIndex.new(rows.map { |row| [row[:namespace], row[:old_path]] })
      Daru::DataFrame.new(
        rows.each_with_object({}) do |row, hash|
          row.each { |key, value| (hash[key] ||= []) << value }
        end,
        order: %i[archive_id namespace period date title approver old_path quantity participating_partition_ids],
        index: index
      )
    end
  end

  # Frozen result of restoring an old approved subtotal. The value and the
  # participating partition ids both come from the archive record itself.
  class RestoredSubtotal
    attr_reader :entry, :restored_at

    def initialize(entry)
      @entry = entry
      @restored_at = Time.now
    end

    def quantity(path:)
      @entry.quantity_for(path)
    end

    def participating_partition_ids
      @entry.participating_partition_ids
    end

    def provenance
      @entry.provenance
    end

    def to_h
      {
        archive_id: @entry.id,
        lines: @entry.lines,
        restored_at: @restored_at,
        provenance: provenance
      }
    end
  end

  # A category/subcategory subtotal fact extracted from a daily sheet, a signed
  # subcategory sheet or an archive line. `coverage_partition_ids` records the
  # partitions whose data the subtotal aggregates; overlapping coverage plus
  # equal scope/path is what makes two subtotals duplicates.
  class SubtotalFact
    attr_reader :uid, :id, :source_kind, :source_id, :namespace, :period,
                :date, :old_path, :quantity, :signed, :approver,
                :coverage_partition_ids, :ref

    def initialize(uid:, id:, source_kind:, source_id:, namespace:, old_path:,
                   quantity:, period: nil, date: nil, signed: false,
                   approver: nil, coverage_partition_ids: nil, ref: nil)
      @uid = uid
      @id = id
      @source_kind = source_kind
      @source_id = source_id.to_s
      @namespace = namespace.to_s
      @period = period
      @date = date
      @old_path = Helpers.normalize_path(old_path)
      @quantity = Helpers.integer_quantity(quantity)
      @signed = signed
      @approver = approver
      @coverage_partition_ids = Array(coverage_partition_ids || [@source_id]).map(&:to_s)
      @ref = ref
    end

    def time_key
      @date || @period
    end

    def scope_key
      [@namespace, time_key, @old_path.join('/')]
    end

    def overlaps_coverage?(other)
      (@coverage_partition_ids & other.coverage_partition_ids).any?
    end
  end

  # A detected overlap between subtotal sources that would double-count the
  # same remainder if both were added.
  class Conflict
    attr_reader :kind, :facts, :reason

    def initialize(facts, kind: :overlapping_subtotals,
                   reason: 'Multiple subtotal sources report the same scope and share underlying partitions')
      @kind = kind
      @facts = facts
      @reason = reason
    end

    def source_ids
      @facts.map(&:source_id).uniq
    end

    # Every partition/table named by the conflicting sources.
    def conflicting_partition_ids
      @facts.flat_map(&:coverage_partition_ids).uniq
    end

    # The intersection of covered partitions: the smallest partition set the
    # contradiction can be checked against.
    def overlapping_partition_ids
      coverages = @facts.map(&:coverage_partition_ids)
      coverages.reduce { |acc, coverage| acc & coverage } || []
    end

    # The verifiable minimal scope: time key, namespace, finest common old
    # category path and (when a crosswalk is supplied) its new-tree node.
    # `overlapping_partition_ids` is the intersection of the sources' covered
    # partitions (the tightest shared range); when the sources only name
    # themselves, `minimal_partition_ids` falls back to the reporting source
    # ids, which are themselves the smallest checkable range.
    def minimal_range(crosswalk: nil)
      first = @facts.first
      mapped = crosswalk&.map(scope: first.namespace, old_path: first.old_path)
      shared_partitions = overlapping_partition_ids
      {
        kind: @kind,
        reason: @reason,
        namespace: first.namespace,
        time_key: first.time_key,
        old_category_path: first.old_path,
        old_category: first.old_path.first,
        new_category_path: mapped&.new_path,
        new_category: mapped&.new_category,
        overlapping_partition_ids: shared_partitions,
        minimal_partition_ids: shared_partitions.empty? ? source_ids : shared_partitions,
        conflicting_source_ids: source_ids,
        conflicting_partition_ids: conflicting_partition_ids,
        amounts: @facts.map do |fact|
          { source_id: fact.source_id, source_kind: fact.source_kind,
            quantity: fact.quantity, signed: fact.signed,
            coverage_partition_ids: fact.coverage_partition_ids }
        end
      }
    end

    def to_h(crosswalk: nil)
      minimal_range(crosswalk: crosswalk)
    end
  end

  # Collection of conflicts found while building a ledger.
  class ConflictReport
    attr_reader :conflicts

    def initialize(conflicts = [])
      @conflicts = conflicts
    end

    def empty?
      @conflicts.empty?
    end

    def count
      @conflicts.size
    end

    def each(&block)
      return enum_for(:each) unless block_given?
      @conflicts.each(&block)
    end

    def partition_ids
      @conflicts.flat_map(&:conflicting_partition_ids).uniq
    end

    def to_a
      @conflicts
    end
  end

  # Raised by strict builders when overlapping subtotals were detected.
  class OverlapConflictError < StandardError
    attr_reader :report

    def initialize(report)
      @report = report
      super("Overlapping subtotals detected: #{report.count} conflict(s) " \
            "in partitions #{report.partition_ids.inspect}")
    end
  end

  # A non-overlap rollup problem, e.g. signed children sum above the parent
  # total. Carries the same minimal-range information as a conflict.
  class BuildProblem
    attr_reader :kind, :message, :range

    def initialize(kind, message, range = {})
      @kind = kind
      @message = message
      @range = range
    end

    def to_h
      { kind: @kind, message: @message, range: @range }
    end
  end

  # One published ledger line. Lines are disjoint additive rows: the builder
  # never publishes a parent control total and its finer children as separate
  # additive lines at the same time.
  class LedgerLine
    attr_reader :line_id, :period, :date, :time_key, :namespace, :store,
                :new_path, :new_category, :new_subcategory,
                :product, :product_name, :temperature,
                :old_path, :old_category, :old_subcategory, :old_code,
                :quantity, :grain, :role, :status,
                :source_kind, :source_id, :source_ref, :approved, :note, :basis

    def initialize(**attributes)
      attributes.each do |key, value|
        instance_variable_set(:"@#{key}", value)
      end
      @new_path = Array(@new_path).map(&:to_s)
      @new_category ||= @new_path.first
      @new_subcategory ||= @new_path[1]
      @time_key ||= @date || @period
      @quantity = Helpers.integer_quantity(@quantity)
    end

    def product_determined?
      @grain == GRAIN_PRODUCT && @status == STATUS_RESOLVED
    end

    def remainder?
      [STATUS_RESIDUAL, STATUS_MISSING_CODE, STATUS_UNISSUED_CODE].include?(@status)
    end

    def code_state?
      [STATUS_MISSING_CODE, STATUS_UNISSUED_CODE, STATUS_BUSINESS_EMPTY].include?(@status)
    end

    def to_h
      {
        line_id: @line_id, period: @period, date: @date, time_key: @time_key,
        namespace: @namespace, store: @store, new_path: @new_path,
        new_category: @new_category, new_subcategory: @new_subcategory,
        product: @product, product_name: @product_name, temperature: @temperature,
        old_path: @old_path, old_category: @old_category,
        old_subcategory: @old_subcategory, old_code: @old_code, quantity: @quantity,
        grain: @grain, role: @role, status: @status, source_kind: @source_kind,
        source_id: @source_id, source_ref: @source_ref, approved: @approved,
        note: @note, basis: @basis
      }
    end
  end

  # Reconciliation row comparing one original account key with the new ledger.
  class ReconciliationRow
    attr_reader :namespace, :time_key, :old_category, :old_total,
                :new_category, :new_total, :delta, :line_count

    def initialize(**attributes)
      attributes.each { |key, value| instance_variable_set(:"@#{key}", value) }
    end

    def conserved?
      @delta.zero?
    end

    def to_h
      { namespace: @namespace, time_key: @time_key, old_category: @old_category,
        old_total: @old_total, new_category: @new_category, new_total: @new_total,
        delta: @delta, line_count: @line_count, conserved: conserved? }
    end
  end

  # Result of reconciling the new ledger against the original accounts. The
  # original and new aggregates are exposed as separate Daru frames so each
  # side can be reviewed independently.
  class ReconciliationReport
    attr_reader :rows, :old_frame, :new_frame

    def initialize(rows, old_frame:, new_frame:)
      @rows = rows
      @old_frame = old_frame
      @new_frame = new_frame
    end

    def conserved?
      @rows.all?(&:conserved?)
    end

    def differences
      @rows.reject(&:conserved?)
    end

    def to_a
      @rows.map(&:to_h)
    end

    def to_h
      { conserved: conserved?, rows: to_a }
    end
  end

  # The new classification ledger: published lines plus Daru views, resolution
  # reporting and reconciliation against the original accounts.
  class MigrationLedger
    LINE_COLUMNS = %i[
      line_id period date namespace store new_category new_path product
      product_name temperature old_category old_subcategory old_code quantity
      grain role status source_kind source_id source_ref
    ].freeze

    attr_reader :lines, :crosswalk, :tree

    def initialize(lines = [], crosswalk: nil, tree: nil)
      @lines = lines
      @crosswalk = crosswalk
      @tree = tree || NewCategoryTree.new
    end

    def size
      @lines.size
    end

    def add(line)
      @lines << line
      line
    end

    def resolved_product_lines
      @lines.select(&:product_determined?)
    end

    def remainder_lines
      @lines.select(&:remainder?)
    end

    def for_new_category(category)
      target = category.to_s
      @lines.select { |line| line.new_category == target }
    end

    def for_namespace(namespace)
      @lines.select { |line| line.namespace == namespace.to_s }
    end

    def code_state_lines(status)
      @lines.select { |line| line.status == status }
    end

    # Counts of every line status, making the three code/empty states
    # distinguishable as separate buckets.
    def code_state_counts
      @lines.each_with_object(Hash.new(0)) { |line, counts| counts[line.status] += 1 }
    end

    def total_quantity
      @lines.sum(&:quantity)
    end

    # Daru DataFrame of all ledger lines with a Daru::CategoricalIndex on
    # [new category, product-or-grain]. Standard Daru index and `where`
    # interfaces read the converted records.
    def ledger_table
      frame_for(@lines)
    end
    alias to_daru ledger_table
    alias to_dataframe ledger_table

    # Only the traceable, product-resolved explicit conversion records.
    def explicit_table
      frame_for(resolved_product_lines)
    end

    # Per new-tree node: the finest grain actually determined, the amounts
    # determined at product/subcategory level and the unsupported remainder
    # parked at the parent.
    def resolution_report
      nodes = @lines.filter_map { |line| line.new_category }.uniq.sort
      nodes.map { |node| node_report(node) }
    end

    def node_report(node)
      node_lines = for_new_category(node)
      product_lines = node_lines.select { |line| line.grain == GRAIN_PRODUCT && line.status == STATUS_RESOLVED }
      subcategory_lines = node_lines.select { |line| line.grain == GRAIN_SUBCATEGORY && line.status == STATUS_SIGNED }
      category_lines = node_lines.reject { |line| product_lines.include?(line) || subcategory_lines.include?(line) }
      remainder_lines = node_lines.select(&:remainder?)

      finest =
        if product_lines.any? then GRAIN_PRODUCT
        elsif subcategory_lines.any? then GRAIN_SUBCATEGORY
        else GRAIN_CATEGORY
        end

      remainder_breakdown = Hash.new(0)
      remainder_lines.each { |line| remainder_breakdown[line.status] += line.quantity }

      {
        node: node,
        total_quantity: node_lines.sum(&:quantity),
        finest_determined_level: finest,
        determined_at_product: product_lines.sum(&:quantity),
        determined_at_subcategory: subcategory_lines.sum(&:quantity),
        category_level_quantity: category_lines.sum(&:quantity),
        unsupported_remainder: remainder_lines.sum(&:quantity),
        remainder_breakdown: remainder_breakdown,
        status_counts: node_lines.each_with_object(Hash.new(0)) { |line, counts| counts[line.status] += 1 },
        line_ids: node_lines.map(&:line_id)
      }
    end

    # Reconciles against original account rows (hashes with namespace, time_key
    # or period/date, old_path/old_category and quantity).
    def reconcile(old_accounts)
      account_rows = Array(old_accounts).map do |account|
        account = account.to_h if account.respond_to?(:to_h) && !account.is_a?(Hash)
        account
      end

      rows = account_rows.map do |account|
        namespace = Helpers.fetch(account, :namespace).to_s
        time_key = Helpers.fetch(account, :time_key) ||
                   Helpers.fetch(account, :date) || Helpers.fetch(account, :period)
        old_path = Helpers.normalize_path(
          Helpers.fetch(account, :old_path) || [Helpers.fetch(account, :old_category) || Helpers.fetch(account, :category)]
        )
        old_category = old_path.first
        old_total = Helpers.integer_quantity(Helpers.fetch(account, :quantity))

        matched = @lines.select do |line|
          line.namespace == namespace &&
            line.time_key == time_key &&
            line.old_path.first.to_s == old_category.to_s
        end

        new_nodes = matched.filter_map { |line| line.new_category }.uniq
        new_total = matched.sum(&:quantity)
        ReconciliationRow.new(
          namespace: namespace, time_key: time_key, old_category: old_category,
          old_total: old_total,
          new_category: new_nodes.size == 1 ? new_nodes.first : new_nodes,
          new_total: new_total, delta: new_total - old_total,
          line_count: matched.size
        )
      end

      ReconciliationReport.new(
        rows,
        old_frame: old_account_frame(account_rows),
        new_frame: new_account_frame(rows)
      )
    end

    def to_h
      { lines: @lines.map(&:to_h), resolution_report: resolution_report }
    end

    private

    def frame_for(lines)
      data = LINE_COLUMNS.each_with_object({}) { |column, hash| hash[column] = [] }
      lines.each do |line|
        attributes = line.to_h
        LINE_COLUMNS.each do |column|
          value = attributes[column]
          value = value.join('/') if column == :new_path && value.is_a?(Array)
          data[column] << value
        end
      end
      index = Daru::CategoricalIndex.new(
        lines.map { |line| [line.new_category || 'UNMAPPED', line.product || line.grain.to_s] }
      )
      Daru::DataFrame.new(data, order: LINE_COLUMNS, index: index)
    end

    def old_account_frame(accounts)
      rows = accounts.map do |account|
        {
          namespace: Helpers.fetch(account, :namespace),
          time_key: Helpers.fetch(account, :time_key) ||
                    Helpers.fetch(account, :date) || Helpers.fetch(account, :period),
          old_category: Helpers.normalize_path(
            Helpers.fetch(account, :old_path) || [Helpers.fetch(account, :old_category)]
          ).first,
          quantity: Helpers.integer_quantity(Helpers.fetch(account, :quantity)),
          source_partition_id: Helpers.fetch(account, :source_partition_id)
        }
      end
      index = Daru::CategoricalIndex.new(rows.map { |row| [row[:namespace], row[:old_category]] })
      Daru::DataFrame.new(
        rows.each_with_object({}) { |row, hash| row.each { |key, value| (hash[key] ||= []) << value } },
        order: %i[namespace time_key old_category quantity source_partition_id],
        index: index
      )
    end

    def new_account_frame(rows)
      rows = rows.map(&:to_h)
      index = Daru::CategoricalIndex.new(rows.map { |row| [row[:namespace], row[:new_category].to_s] })
      Daru::DataFrame.new(
        rows.each_with_object({}) { |row, hash| row.each { |key, value| (hash[key] ||= []) << value } },
        order: %i[namespace time_key old_category old_total new_category new_total delta conserved],
        index: index
      )
    end
  end

  # Outcome of a builder run: the ledger plus conflict/problem/gap reports.
  class BuildResult
    attr_reader :ledger, :conflict_report, :problems, :mapping_gaps,
                :facts, :quarantined_fact_ids

    def initialize(ledger:, conflict_report:, problems:, mapping_gaps:, facts:, quarantined_fact_ids:)
      @ledger = ledger
      @conflict_report = conflict_report
      @problems = problems
      @mapping_gaps = mapping_gaps
      @facts = facts
      @quarantined_fact_ids = quarantined_fact_ids
    end

    def conflicts?
      !@conflict_report.empty?
    end

    def ok?
      @conflict_report.empty? && @problems.empty? && @mapping_gaps.empty?
    end

    def raise_if_conflicts!
      raise OverlapConflictError.new(@conflict_report) if conflicts?
      self
    end
  end

  # Orchestrates ingestion, code resolution, rollup/remainder derivation and
  # overlap detection into a {MigrationLedger}.
  class LedgerBuilder
    def initialize(crosswalk: nil, tree: nil, registry: nil)
      @crosswalk = crosswalk || CategoryCrosswalk.new
      @tree = tree || NewCategoryTree.new
      @registry = registry
      @line_sequence = 0
    end

    def build(partitions: [], archives: [])
      partitions = partitions.map { |partition| partition.is_a?(Partition) ? partition : Partition.new(**partition) }
      archives = archives.map { |archive| archive.is_a?(ArchiveEntry) ? archive : ArchiveEntry.new(**archive) }

      facts = extract_facts(partitions, archives)
      conflict_report, quarantined_ids = detect_conflicts(facts)
      active_facts = facts.reject { |fact| quarantined_ids.include?(fact.uid) }

      lines = []
      mapping_gaps = []
      problems = []

      partitions.each { |partition| build_detail_lines(partition, lines, mapping_gaps) if partition.detail? }
      partitions.each { |partition| build_empty_lines(partition, lines, mapping_gaps) }
      build_rollup_lines(active_facts, lines, mapping_gaps, problems)

      ledger = MigrationLedger.new(lines, crosswalk: @crosswalk, tree: @tree)
      BuildResult.new(
        ledger: ledger,
        conflict_report: conflict_report,
        problems: problems,
        mapping_gaps: mapping_gaps,
        facts: facts,
        quarantined_fact_ids: quarantined_ids
      )
    end

    # Builds and raises {OverlapConflictError} when overlapping subtotals exist.
    def build!(partitions: [], archives: [])
      result = build(partitions: partitions, archives: archives)
      result.raise_if_conflicts!
      result
    end

    private

    def next_line_id
      @line_sequence += 1
      format('L-%04d', @line_sequence)
    end

    def extract_facts(partitions, archives)
      facts = []
      sequence = 0
      add_fact = lambda do |attributes|
        sequence += 1
        facts << SubtotalFact.new(**attributes.merge(uid: "FACT-#{sequence}"))
      end

      partitions.each do |partition|
        case partition.kind
        when SOURCE_DAILY.to_sym, :daily
          partition.rows.each_with_index do |row, index|
            add_fact.call(
              id: "#{partition.id}-daily-#{index + 1}",
              source_kind: SOURCE_DAILY,
              source_id: partition.id,
              namespace: partition.namespace,
              period: partition.period,
              date: partition.date,
              old_path: path_from_row(row),
              quantity: row[:quantity],
              signed: partition.signed == true,
              approver: partition.approver,
              coverage_partition_ids: partition.participating_partition_ids,
              ref: row[:ref]
            )
          end
        when SOURCE_SUBTOTAL.to_sym, :subtotals
          partition.rows.each_with_index do |row, index|
            add_fact.call(
              id: "#{partition.id}-sub-#{index + 1}",
              source_kind: SOURCE_SUBTOTAL,
              source_id: partition.id,
              namespace: partition.namespace,
              period: partition.period,
              date: partition.date,
              old_path: path_from_row(row),
              quantity: row[:quantity],
              signed: partition.signed == true,
              approver: partition.approver,
              coverage_partition_ids: partition.participating_partition_ids,
              ref: row[:ref]
            )
          end
        end
      end

      archives.each do |archive|
        archive.lines.each_with_index do |line, index|
          add_fact.call(
            id: "#{archive.id}-line-#{index + 1}",
            source_kind: SOURCE_ARCHIVE,
            source_id: archive.id,
            namespace: archive.namespace,
            period: archive.period,
            date: archive.date,
            old_path: line[:old_path],
            quantity: line[:quantity],
            signed: archive.signed,
            approver: archive.approver,
            coverage_partition_ids: archive.participating_partition_ids,
            ref: archive.id
          )
        end
      end

      facts
    end

    def path_from_row(row)
      Helpers.normalize_path([row[:old_category], row[:old_subcategory]])
    end

    def detect_conflicts(facts)
      overlapping = []
      facts.each_with_index do |fact, index|
        facts[(index + 1)..].each do |other|
          overlapping << [fact, other] if overlapping_statistic?(fact, other)
        end
      end

      clusters = cluster_conflict_facts(overlapping)
      conflicts = clusters.map { |cluster| Conflict.new(cluster) }
      report = ConflictReport.new(conflicts)

      # Keep the first fact in ingestion order per conflict cluster; quarantine
      # the duplicate re-reports so a remainder is never added twice.
      quarantined = []
      clusters.each do |cluster|
        ordered = facts.select { |fact| cluster.include?(fact) }
        ordered.drop(1).each { |fact| quarantined << fact.uid }
      end

      [report, quarantined]
    end

    def overlapping_statistic?(fact, other)
      # Two aggregate statements for the same namespaced time/category scope
      # are overlapping subtotals. Shared coverage partitions (when declared)
      # sharpen the minimal verifiable range but are not required: two tables
      # reporting the same scope are themselves the contradictory partitions.
      fact.uid != other.uid &&
        fact.namespace == other.namespace &&
        fact.time_key == other.time_key &&
        fact.old_path == other.old_path
    end

    def cluster_conflict_facts(pairs)
      adjacency = Hash.new { |hash, key| hash[key] = [] }
      pairs.each do |left, right|
        adjacency[left.uid] << right
        adjacency[right.uid] << left
      end

      all_facts = pairs.flat_map { |pair| pair }.uniq
      visited = {}
      clusters = []
      all_facts.each do |start_fact|
        next if visited[start_fact.uid]

        component = []
        queue = [start_fact]
        until queue.empty?
          fact = queue.shift
          next if visited[fact.uid]
          visited[fact.uid] = true
          component << fact
          adjacency[fact.uid].each { |neighbor| queue << neighbor unless visited[neighbor.uid] }
        end
        clusters << component
      end
      clusters
    end

    def build_detail_lines(partition, lines, mapping_gaps)
      partition.rows.each_with_index do |row, index|
        ref = row[:ref] || "#{partition.id}-row-#{index + 1}"
        old_path = path_from_row(row)
        mapping = @crosswalk.map(scope: partition.namespace, old_path: old_path)
        mapping_gaps << mapping_gap(partition, ref, old_path) if mapping.nil?

        if row[:empty]
          lines << build_line(
            line_id: next_line_id, partition: partition, row: row, ref: ref,
            old_path: old_path, mapping: mapping,
            quantity: row[:quantity], grain: GRAIN_CATEGORY, role: ROLE_EMPTY_FACT,
            status: STATUS_BUSINESS_EMPTY, source_kind: SOURCE_DETAIL,
            approved: partition.signed == true, note: row[:note] || '行内明确标记业务为空'
          )
          next
        end

        resolution = partition.dictionary.resolve(row[:short_code])
        if resolution.resolved?
          entry = resolution.entry
          lines << build_line(
            line_id: next_line_id, partition: partition, row: row, ref: ref,
            old_path: old_path, mapping: mapping,
            quantity: row[:quantity], grain: GRAIN_PRODUCT, role: ROLE_DETAIL,
            status: STATUS_RESOLVED, source_kind: SOURCE_DETAIL,
            product: entry.product, product_name: entry.name,
            temperature: entry.temperature_label,
            approved: partition.signed == true
          )
        else
          lines << build_line(
            line_id: next_line_id, partition: partition, row: row, ref: ref,
            old_path: old_path, mapping: mapping,
            quantity: row[:quantity], grain: GRAIN_CATEGORY, role: ROLE_DETAIL,
            status: resolution.status, source_kind: SOURCE_DETAIL,
            note: resolution.missing_code? ? '明细缺少商品短码' : '旧本地字典未发放该短码'
          )
        end
      end
    end

    def build_empty_lines(partition, lines, mapping_gaps)
      partition.empty_declarations.each_with_index do |declaration, index|
        ref = "EMPTY-#{partition.id}-#{index + 1}"
        old_path = Helpers.normalize_path([declaration[:old_category], declaration[:old_subcategory]])
        mapping = @crosswalk.map(scope: partition.namespace, old_path: old_path)
        mapping_gaps << mapping_gap(partition, ref, old_path) if mapping.nil?
        lines << build_line(
          line_id: next_line_id, partition: partition, row: declaration, ref: ref,
          old_path: old_path, mapping: mapping,
          quantity: declaration[:quantity] || 0, grain: GRAIN_CATEGORY,
          role: ROLE_EMPTY_FACT, status: STATUS_BUSINESS_EMPTY,
          source_kind: SOURCE_EMPTY, approved: true,
          note: declaration[:note] || '明确声明该范围业务真实为空'
        )
      end
    end

    def build_rollup_lines(facts, lines, mapping_gaps, problems)
      facts.group_by { |fact| [fact.namespace, fact.time_key] }.each do |(namespace, time_key), group|
        by_path = Hash.new(0)
        signed_by_path = {}
        group.each do |fact|
          by_path[fact.old_path] += fact.quantity
          signed_by_path[fact.old_path] = signed_by_path[fact.old_path] == true || fact.signed
        end

        paths = by_path.keys
        direct_children = Hash.new { |hash, key| hash[key] = [] }
        paths.each do |parent|
          paths.each do |candidate|
            next if parent == candidate
            if candidate.length == parent.length + 1 && candidate.first(parent.length) == parent
              direct_children[parent] << candidate
            end
          end
        end

        roots = paths.reject do |path|
          paths.any? { |prefix| prefix.length < path.length && path.first(prefix.length) == prefix }
        end

        roots.each do |root_path|
          emit_rollup_path(
            path: root_path, by_path: by_path, signed_by_path: signed_by_path,
            direct_children: direct_children, namespace: namespace, time_key: time_key,
            lines: lines, mapping_gaps: mapping_gaps, problems: problems
          )
        end
      end
    end

    def emit_rollup_path(path:, by_path:, signed_by_path:, direct_children:,
                         namespace:, time_key:, lines:, mapping_gaps:, problems:)
      mapping = @crosswalk.map(scope: namespace, old_path: path)
      if mapping.nil?
        mapping_gaps << { namespace: namespace, time_key: time_key, old_path: path }
      end

      children = direct_children[path]
      grain = path.length <= 1 ? GRAIN_CATEGORY : GRAIN_SUBCATEGORY

      if children.empty?
        status = signed_by_path[path] ? STATUS_SIGNED : STATUS_REPORTED
        role = signed_by_path[path] ? ROLE_SIGNED_CHILD : ROLE_REPORTED_TOTAL
        lines << LedgerLine.new(
          line_id: next_line_id, period: nil, date: time_key, time_key: time_key,
          namespace: namespace, store: namespace,
          new_path: mapping&.new_path || [],
          old_path: path, old_category: path.first, old_subcategory: path[1],
          quantity: by_path[path], grain: grain, role: role, status: status,
          source_kind: SOURCE_SUBTOTAL, source_id: 'rollup', source_ref: path.join('/'),
          approved: signed_by_path[path],
          basis: signed_by_path[path] ? '已签小计直接公布' : '类级总计（无更细依据，不摊分）'
        )
        return
      end

      children_total = children.sum { |child| by_path[child] }
      residual = by_path[path] - children_total

      if residual.negative?
        problems << BuildProblem.new(
          :rollup_contradiction,
          "Signed children total #{children_total} exceeds parent #{by_path[path]} " \
          "at #{namespace}/#{time_key}/#{path.join('/')}",
          {
            namespace: namespace, time_key: time_key, old_category_path: path,
            parent_quantity: by_path[path], children_quantity: children_total,
            child_paths: children.map(&:join)
          }
        )
      elsif residual.positive?
        lines << LedgerLine.new(
          line_id: next_line_id, period: nil, date: time_key, time_key: time_key,
          namespace: namespace, store: namespace,
          new_path: mapping&.new_path || [],
          old_path: path, old_category: path.first, old_subcategory: path[1],
          quantity: residual, grain: grain, role: ROLE_RESIDUAL, status: STATUS_RESIDUAL,
          source_kind: SOURCE_SUBTOTAL, source_id: 'rollup', source_ref: path.join('/'),
          approved: false,
          basis: "parent #{by_path[path]} - signed children #{children_total}"
        )
      end

      children.each do |child|
        emit_rollup_path(
          path: child, by_path: by_path, signed_by_path: signed_by_path,
          direct_children: direct_children, namespace: namespace, time_key: time_key,
          lines: lines, mapping_gaps: mapping_gaps, problems: problems
        )
      end
    end

    def build_line(line_id:, partition:, row:, ref:, old_path:, mapping:, quantity:, grain:,
                   role:, status:, source_kind:, product: nil, product_name: nil,
                   temperature: nil, approved: false, note: nil)
      LedgerLine.new(
        line_id: line_id,
        period: partition.period, date: partition.date, time_key: partition.time_key,
        namespace: partition.namespace, store: partition.store,
        new_path: mapping&.new_path || [],
        product: product, product_name: product_name, temperature: temperature,
        old_path: old_path,
        old_category: row[:old_category] || old_path.first,
        old_subcategory: row[:old_subcategory] || old_path[1],
        old_code: row[:short_code],
        quantity: quantity, grain: grain, role: role, status: status,
        source_kind: source_kind, source_id: partition.id, source_ref: ref,
        approved: approved, note: note
      )
    end

    def mapping_gap(partition, ref, old_path)
      { namespace: partition.namespace, source_id: partition.id, source_ref: ref, old_path: old_path }
    end
  end

  # Convenience facade for a one-shot migration build.
  def self.build(partitions:, archives: [], crosswalk: nil, tree: nil)
    LedgerBuilder.new(crosswalk: crosswalk, tree: tree).build(
      partitions: partitions, archives: archives
    )
  end
end

# Make the same API reachable under the Daru namespace for callers that only
# `require 'daru'`. The own-constant check is required: inherited lookup would
# otherwise see the top-level `Settlement` module and skip the alias.
module Daru
  const_set(:Settlement, ::Settlement) unless Daru.const_defined?(:Settlement, false)
end

# Descriptive top-level aliases for the monthly-settlement migration entry
# point.
MonthlySettlement = Settlement unless defined?(MonthlySettlement)
SettlementMigration = Settlement unless defined?(SettlementMigration)
