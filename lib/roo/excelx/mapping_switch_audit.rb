# frozen_string_literal: true

module Roo
  class Excelx
    # Audits the switch from an old item-number mapping to a new one against a
    # single workbook, the archive party's same-item row manifest and the two
    # mappings.
    #
    # The audit only reads what is stored in the package (raw values, cached
    # formula values, number formats and the raw worksheet XML). Formulas are
    # never recalculated: a formula cell without a cached <v> stays pending,
    # even when a usable backup number sits next to it.
    class MappingSwitchAudit
      # Reading modes supported by a mapping.
      MODES = %i[text number_raw display].freeze

      # Renders a stored raw value through a reading mode, reusing Roo's own
      # number formatter for leading-zero display values.
      def self.render_value(fact, raw, mode)
        return nil if raw.nil?
        return raw.to_s unless mode == :display
        return raw.to_s if fact.cell_type == :string

        number = Cell::Number.new(
          raw.to_s,
          nil,
          [:numeric_or_formula, fact.format || "General"],
          fact.style,
          nil,
          Coordinate.new(fact.row, fact.column)
        )
        number.formatted_value.to_s
      end

      # A single mapping rule: how to read the main cell, when a backup column
      # may be borrowed, and how to read that backup.
      class Spec
        attr_reader :name, :main_mode, :blank_kind, :backup_column, :backup_mode

        def initialize(name:, main_mode:, blank_kind: nil, backup_column: nil, backup_mode: nil)
          raise ArgumentError, "unknown main mode #{main_mode.inspect}" unless MappingSwitchAudit::MODES.include?(main_mode)
          if blank_kind && !%i[blank absent].include?(blank_kind)
            raise ArgumentError, "blank_kind must be :blank or :absent"
          end
          if backup_column
            raise ArgumentError, "backup mode required when a backup column is given" unless backup_mode
            raise ArgumentError, "unknown backup mode #{backup_mode.inspect}" unless MappingSwitchAudit::MODES.include?(backup_mode)
          end
          if blank_kind && backup_column.nil?
            raise ArgumentError, "a backup column is required when blank_kind is set"
          end

          @name = name
          @main_mode = main_mode
          @blank_kind = blank_kind
          @backup_column = normalize_column(backup_column)
          @backup_mode = backup_mode
        end

        private

        def normalize_column(column)
          return nil if column.nil?
          return column.upcase if column.is_a?(::String)

          Roo::Utils.number_to_letter(column.to_i)
        end
      end

      # Everything the package stores about one cell, without interpreting it
      # through either mapping yet.
      class Fact
        attr_reader :sheet, :ref, :row, :column, :kind, :formula, :raw_value, :cell_type, :style, :format

        def initialize(sheet:, ref:, row:, column:, kind:, formula: nil, raw_value: nil,
                       cell_type: nil, style: 0, format: nil)
          @sheet = sheet
          @ref = ref
          @row = row
          @column = column
          @kind = kind
          @formula = formula
          @raw_value = raw_value
          @cell_type = cell_type
          @style = style
          @format = format
        end

        def key
          "#{sheet}!#{ref}"
        end

        def location
          { sheet: sheet, ref: ref, row: row, column: column }
        end

        def uncached_formula?
          kind == :uncached_formula
        end
      end

      # The outcome of reading one cell through one mapping.
      class Readout
        attr_reader :status, :value, :source, :detail

        def initialize(status:, value: nil, source: nil, detail: nil)
          @status = status
          @value = value
          @source = source
          @detail = detail
        end

        def usable?
          status == :value
        end

        def pending?
          status != :value
        end

        def to_h
          hash = { status: status }
          hash[:value] = value if value
          hash[:source] = source if source
          hash[:detail] = detail if detail
          hash
        end
      end

      # A manifest row: one alias row of one physical item in one unit. The
      # backup cell is derived from the mapping's backup column on this row.
      class Record
        attr_reader :unit, :item, :main, :main_ref, :sheet

        def initialize(unit:, item:, sheet:, main_ref:)
          @unit = unit
          @item = item
          @sheet = sheet
          @main = Roo::Utils.extract_coordinate(main_ref)
          @main_ref = main_ref
        end

        def main_key
          "#{sheet}!#{main_ref}"
        end

        def backup_ref(spec)
          return nil unless spec.backup_column

          "#{spec.backup_column}#{@main.row}"
        end
      end

      # One physical item, possibly represented by several alias rows.
      class Item
        attr_reader :unit, :item, :records

        def initialize(unit, item)
          @unit = unit
          @item = item
          @records = []
        end

        def id
          "#{unit}/#{item}"
        end
      end

      # Why an item cannot be resolved, with every cell that blocks it.
      class PendingBlock
        attr_reader :item_id, :cell_key, :reason, :location, :rule

        def initialize(item_id:, cell_key:, reason:, location:, rule:)
          @item_id = item_id
          @cell_key = cell_key
          @reason = reason
          @location = location
          @rule = rule
        end

        def to_h
          { item: item_id, cell: cell_key, rule: rule, reason: reason, location: location }
        end
      end

      def initialize(workbook)
        unless workbook.is_a?(Roo::Excelx)
          raise ArgumentError, "MappingSwitchAudit needs a Roo::Excelx workbook"
        end

        @workbook = workbook
        @facts = {}
      end

      # rows        : Array of hashes with :unit, :item, :sheet and :main (an
      #               A1 reference to the row's main cell). Alias rows of the
      #               same item, even on different worksheets, are merged.
      # old_mapping/new_mapping : Spec or Hash describing the reading mode and
      #               the backup column to borrow for the declared blank kind.
      # candidates  : Hash mapping "Sheet!A1" to an exhaustive Array of raw
      #               cached values supplied by the data provider.
      # units       : optional Array of unit ids to limit the audit to.
      def audit(rows:, old_mapping:, new_mapping:, candidates: {}, units: nil)
        old_spec = coerce_spec(old_mapping, :old)
        new_spec = coerce_spec(new_mapping, :new)
        records = build_records(rows, units)
        items = group_items(records)
        candidate_map = normalize_candidates(candidates)

        unit_reports = items.keys.sort.map do |unit|
          build_unit_report(unit, items[unit].values, old_spec, new_spec, candidate_map)
        end

        Report.new(
          unit_reports: unit_reports,
          old_mapping: old_spec,
          new_mapping: new_spec
        )
      end

      private

      def coerce_spec(spec, default_name)
        return spec if spec.is_a?(Spec)

        options = spec.dup
        options[:name] ||= default_name
        Spec.new(**options)
      end

      def build_records(rows, units)
        selected = units ? rows.select { |row| units.include?(row[:unit]) } : rows
        selected.map do |row|
          Record.new(
            unit: row[:unit],
            item: row[:item],
            sheet: row[:sheet],
            main_ref: row[:main]
          )
        end
      end

      def group_items(records)
        records.each_with_object({}) do |record, units|
          units[record.unit] ||= {}
          units[record.unit][record.item] ||= Item.new(record.unit, record.item)
          units[record.unit][record.item].records << record
        end
      end

      def normalize_candidates(candidates)
        candidates.each_with_object({}) do |(key, values), hash|
          hash[key.to_s] = Array(values).map(&:to_s)
        end
      end

      def build_unit_report(unit, items, old_spec, new_spec, candidate_map)
        variables = collect_variables(items, candidate_map)
        fixed = resolve_fixed(items, old_spec, new_spec)
        blockers = collect_blockers(unit, items, old_spec, new_spec, variables)

        old_completions = solve(unit, items, old_spec, fixed, variables, :old)
        new_completions = solve(unit, items, new_spec, fixed, variables, :new)
        common_completions = common_completions(unit, variables, items, old_spec, new_spec, fixed)

        UnitReport.new(
          unit: unit,
          items: items,
          old_mapping: old_spec,
          new_mapping: new_spec,
          variables: variables,
          fixed: fixed,
          blockers: blockers,
          old_completions: old_completions,
          new_completions: new_completions,
          common_completions: common_completions
        )
      end

      # Cells that need a provider completion: uncached formulas the provider
      # has covered with an exhaustive candidate list.
      def collect_variables(items, candidate_map)
        variables = {}
        each_main_fact(items) do |_item, fact|
          next unless fact.uncached_formula?

          raws = candidate_map[fact.key]
          next unless raws && !raws.empty?

          variables[fact.key] = Variable.new(
            fact: fact,
            raw_candidates: raws.uniq
          )
        end
        variables
      end

      # Uncached / blank / absent cells that still cannot produce a value under
      # a mapping, including uncached cells the provider gave no candidates for.
      def collect_blockers(unit, items, old_spec, new_spec, variables)
        blockers = []
        items.each do |item|
          item.records.each do |record|
            fact = fact_for(record.sheet, record.main)
            [[old_spec, :old], [new_spec, :new]].each do |spec, rule|
              readout = read_main(record, fact, spec)
              next if readout.usable?
              next if variables.key?(fact.key)

              blockers << PendingBlock.new(
                item_id: item.id,
                cell_key: fact.key,
                reason: readout.detail || readout.status.to_s,
                location: fact.location,
                rule: rule
              )
            end
          end
        end
        blockers.uniq { |block| [block.item_id, block.cell_key, block.rule, block.reason] }
      end

      def resolve_fixed(items, old_spec, new_spec)
        fixed = { old: {}, new: {} }
        items.each do |item|
          item.records.each do |record|
            fact = fact_for(record.sheet, record.main)
            fixed[:old][record.main_key] = read_main(record, fact, old_spec)
            fixed[:new][record.main_key] = read_main(record, fact, new_spec)
          end
        end
        fixed
      end

      def solve(unit, items, spec, fixed, variables, rule_key)
        readouts = fixed[rule_key]
        return [] if fixed_blocked?(items, readouts, variables)
        return [] unless consistent?({}, variables, items, readouts, spec)
        return [Completion.empty(rule_key, unit, spec)] if variables.empty?

        assignments = backtrack(
          variables.keys,
          variables,
          {},
          items,
          readouts,
          spec
        )
        assignments.map { |assignment| Completion.new(rule: rule_key, unit: unit, assignment: assignment, spec: spec) }
      end

      # Only fixed cells that neither mapping can turn into a value block the
      # solve; provider-covered variables are excluded because they are decided
      # during backtracking instead.
      def fixed_blocked?(items, readouts, variables)
        items.any? do |item|
          item.records.any? do |record|
            next false if variables.key?(record.main_key)

            readouts[record.main_key]&.pending?
          end
        end
      end

      # Backtracking chooses raw provider candidates; rendering through the
      # mapping happens only when checking consistency and emitting completions.
      def backtrack(keys, variables, chosen_raw, items, fixed_readouts, spec)
        return [chosen_raw.dup] if keys.empty?

        key = keys.first
        remaining = keys.drop(1)
        solutions = []
        variables[key].raw_candidates.each do |raw|
          chosen_raw[key] = raw
          next unless consistent?(chosen_raw, variables, items, fixed_readouts, spec)

          solutions.concat(backtrack(remaining, variables, chosen_raw, items, fixed_readouts, spec))
        end
        chosen_raw.delete(key)
        solutions
      end

      def consistent?(chosen_raw, variables, items, fixed_readouts, spec)
        item_values = {}
        items.each do |item|
          values = item.records.map { |record| item_value(record, chosen_raw, variables, fixed_readouts, spec) }.compact.uniq
          return false if values.length > 1

          item_values[item.id] = values.first
        end

        used = {}
        item_values.each do |item_id, value|
          next if value.nil?
          return false if used[value] && used[value] != item_id

          used[value] = item_id
        end
        true
      end

      def item_value(record, chosen_raw, variables, fixed_readouts, spec)
        key = record.main_key
        if chosen_raw.key?(key)
          render_raw(variables[key].fact, chosen_raw[key], spec.main_mode)
        else
          readout = fixed_readouts[key]
          readout&.usable? ? readout.value : nil
        end
      end

      # A single completion must work for both mappings. Variable cells keep
      # the same chosen raw candidate under both rules, while fixed cells are
      # re-read through each mapping's own main/backup rules.
      def common_completions(unit, variables, items, old_spec, new_spec, fixed)
        return [] if fixed_blocked?(items, fixed[:old], variables) || fixed_blocked?(items, fixed[:new], variables)
        return [] unless consistent?({}, variables, items, fixed[:old], old_spec)
        return [] unless consistent?({}, variables, items, fixed[:new], new_spec)

        assignments = common_backtrack(
          variables.keys,
          variables,
          {},
          items,
          fixed,
          old_spec,
          new_spec
        )
        assignments.map do |assignment|
          Completion.new(rule: :common, unit: unit, assignment: assignment, spec: old_spec, new_spec: new_spec)
        end
      end

      def common_backtrack(keys, variables, chosen_raw, items, fixed, old_spec, new_spec)
        return [chosen_raw.dup] if keys.empty?

        key = keys.first
        remaining = keys.drop(1)
        solutions = []
        variables[key].raw_candidates.each do |raw|
          chosen_raw[key] = raw
          next unless common_consistent?(chosen_raw, variables, items, fixed, old_spec, new_spec)

          solutions.concat(common_backtrack(remaining, variables, chosen_raw, items, fixed, old_spec, new_spec))
        end
        chosen_raw.delete(key)
        solutions
      end

      def common_consistent?(chosen_raw, variables, items, fixed, old_spec, new_spec)
        consistent?(chosen_raw, variables, items, fixed[:old], old_spec) &&
          consistent?(chosen_raw, variables, items, fixed[:new], new_spec)
      end

      def each_main_fact(items)
        items.each do |item|
          item.records.each do |record|
            yield(item, fact_for(record.sheet, record.main))
          end
        end
      end

      def read_main(record, fact, spec)
        case fact.kind
        when :value
          Readout.new(
            status: :value,
            value: render_fact(fact, spec.main_mode),
            source: fact.location,
            detail: "main:#{spec.main_mode}"
          )
        when :uncached_formula
          pending(fact, "uncached_formula_no_cached_value")
        when :blank, :absent
          read_blank_like(record, fact, spec)
        else
          pending(fact, "cell_#{fact.kind}")
        end
      end

      def read_blank_like(record, fact, spec)
        unless spec.blank_kind == fact.kind
          return pending(fact, "main_cell_#{fact.kind}_mapping_allows_#{spec.blank_kind || 'none'}")
        end

        backup_ref = record.backup_ref(spec)
        return pending(fact, "no_backup_column_for_#{spec.name}") unless backup_ref

        backup = fact_for(record.sheet, backup_ref)
        read_backup(backup, spec)
      end

      def read_backup(backup, spec)
        case backup.kind
        when :value
          Readout.new(
            status: :value,
            value: render_fact(backup, spec.backup_mode),
            source: backup.location,
            detail: "backup:#{spec.backup_mode}"
          )
        when :uncached_formula
          pending(backup, "backup_uncached_formula")
        when :blank, :absent
          pending(backup, "backup_cell_#{backup.kind}")
        else
          pending(backup, "backup_#{backup.kind}")
        end
      end

      def pending(fact, reason)
        Readout.new(status: fact.kind, source: fact.location, detail: reason)
      end

      def render_fact(fact, mode)
        render_raw(fact, fact.raw_value, mode)
      end

      def render_raw(fact, raw, mode)
        self.class.render_value(fact, raw, mode)
      end

      def fact_for(sheet, ref)
        coordinate = ref.is_a?(String) ? Roo::Utils.extract_coordinate(ref) : ref
        key = "#{sheet}!#{Roo::Utils.number_to_letter(coordinate.column)}#{coordinate.row}"
        @facts[key] ||= load_fact(sheet, coordinate)
      end

      def load_fact(sheet, coordinate)
        element = cell_element(sheet, coordinate)
        ref = "#{Roo::Utils.number_to_letter(coordinate.column)}#{coordinate.row}"

        if element.nil?
          return Fact.new(sheet: sheet, ref: ref, row: coordinate.row, column: coordinate.column, kind: :absent)
        end

        formula = element.at_xpath("f")&.content
        value_node = element.at_xpath("v")
        inline_node = element.at_xpath("is")
        style = (element["s"] || "0").to_i
        format = @workbook.styles.style_format(style).to_s
        cell_type = cell_type_of(element)

        if formula && value_node.nil? && inline_node.nil?
          return Fact.new(sheet: sheet, ref: ref, row: coordinate.row, column: coordinate.column,
                          kind: :uncached_formula, formula: formula, style: style, format: format)
        end

        if value_node.nil? && inline_node.nil?
          return Fact.new(sheet: sheet, ref: ref, row: coordinate.row, column: coordinate.column,
                          kind: :blank, formula: formula, style: style, format: format)
        end

        raw_value = raw_value_of(element, value_node, inline_node, cell_type)
        Fact.new(sheet: sheet, ref: ref, row: coordinate.row, column: coordinate.column,
                 kind: :value, formula: formula, raw_value: raw_value,
                 cell_type: cell_type, style: style, format: format)
      end

      def cell_element(sheet, coordinate)
        index = @workbook.sheets.index(sheet)
        raise ArgumentError, "unknown sheet #{sheet.inspect}" unless index

        doc = sheet_docs[index] ||= begin
          xml = Roo::Utils.load_xml(@workbook.sheet_files[index]).remove_namespaces!
          xml
        end
        ref = "#{Roo::Utils.number_to_letter(coordinate.column)}#{coordinate.row}"
        doc.at_xpath("/worksheet/sheetData/row/c[@r='#{ref}']")
      end

      def cell_type_of(element)
        case element["t"]
        when "s", "inlineStr", "str"
          :string
        when "b"
          :boolean
        else
          :number
        end
      end

      def raw_value_of(element, value_node, inline_node, cell_type)
        case element["t"]
        when "s"
          @workbook.shared_strings[value_node.content.to_i]
        when "inlineStr"
          inline_node.at_xpath("t")&.content.to_s
        else
          value_node.content.to_s
        end
      end

      def sheet_docs
        @sheet_docs ||= {}
      end

      # A provider-covered uncached formula cell and its exhaustive raws.
      class Variable
        attr_reader :fact, :raw_candidates

        def initialize(fact:, raw_candidates:)
          @fact = fact
          @raw_candidates = raw_candidates
        end

        def key
          fact.key
        end

        def to_h
          {
            cell: fact.key,
            formula: fact.formula,
            format: fact.format,
            raw_candidates: raw_candidates
          }
        end
      end

      # One concrete cell-by-cell completion that satisfies a mapping. The
      # assignment stores the chosen raw provider candidate for every variable
      # cell; fixed cells are not part of it.
      class Completion
        attr_reader :rule, :unit, :assignment, :spec, :new_spec

        def initialize(rule:, unit:, assignment:, spec:, new_spec: nil)
          @rule = rule
          @unit = unit
          @assignment = assignment
          @spec = spec
          @new_spec = new_spec
        end

        def self.empty(rule, unit, spec)
          new(rule: rule, unit: unit, assignment: {}, spec: spec)
        end

        def to_h
          { rule: rule, confirmed_raw: assignment }
        end
      end

      # The audit result for one unit; the two mappings are judged independently.
      class UnitReport
        attr_reader :unit, :items, :old_mapping, :new_mapping, :variables,
                    :fixed, :blockers, :old_completions, :new_completions,
                    :common_completions

        def initialize(unit:, items:, old_mapping:, new_mapping:, variables:, fixed:,
                       blockers:, old_completions:, new_completions:, common_completions:)
          @unit = unit
          @items = items
          @old_mapping = old_mapping
          @new_mapping = new_mapping
          @variables = variables
          @fixed = fixed
          @blockers = blockers
          @old_completions = old_completions
          @new_completions = new_completions
          @common_completions = common_completions
        end

        def feasible_old?
          !old_completions.empty?
        end

        def feasible_new?
          !new_completions.empty?
        end

        def simultaneously_feasible?
          !common_completions.empty?
        end

        def pending_cells
          blockers.map(&:cell_key).uniq
        end

        def spec_for(rule)
          rule == :new ? new_mapping : old_mapping
        end

        def variable_item?(item)
          item.records.any? { |record| variables.key?(record.main_key) }
        end

        # Every value an item can take under a rule: the rendered candidates of
        # its pending variable cells plus the fixed values of its alias rows.
        def possible_values(rule)
          spec = spec_for(rule)
          items.each_with_object({}) do |item, hash|
            values = item.records.flat_map do |record|
              variable = variables[record.main_key]
              if variable
                variable.raw_candidates.map do |raw|
                  MappingSwitchAudit.render_value(variable.fact, raw, spec.main_mode)
                end
              else
                readout = fixed[rule][record.main_key]
                readout&.usable? ? [readout.value] : []
              end
            end
            hash[item.id] = values.uniq
          end
        end

        # Two usable alias rows of the same item already resolve to different
        # numbers; this never depends on a provider confirmation.
        def alias_conflicts(rule)
          items.each_with_object([]) do |item, conflicts|
            readouts = item.records.map { |record| fixed[rule][record.main_key] }.select(&:usable?)
            distinct = readouts.map(&:value).uniq
            next if distinct.length < 2

            conflicts << {
              kind: :alias,
              item: item.id,
              values: distinct,
              sources: readouts.map(&:source)
            }
          end
        end

        # Distinct physical items occupying one item number. Hard conflicts use
        # only fixed cells; candidate conflicts flag numbers that would collide
        # for some provider confirmation.
        def occupation_conflicts(rule)
          values_by_item = possible_values(rule)
          fixed_ids = items.reject { |item| variable_item?(item) }.map(&:id)

          owners = {}
          fixed_ids.each do |item_id|
            values_by_item[item_id].each { |value| (owners[value] ||= []) << item_id }
          end

          hard = owners.select { |_value, ids| ids.uniq.length > 1 }.map do |value, ids|
            occupied_conflict(rule, value, ids.uniq.sort, :hard)
          end

          candidate = items.reject { |item| fixed_ids.include?(item.id) }.flat_map do |item|
            values_by_item[item.id].filter_map do |value|
              next unless owners[value]

              occupied_conflict(rule, value, ([item.id] + owners[value]).uniq.sort, :candidate)
            end
          end

          hard + candidate.uniq { |conflict| [conflict[:value], conflict[:items]] }
        end

        def occupied_conflict(rule, value, item_ids, severity)
          {
            kind: :occupied,
            severity: severity,
            value: value,
            items: item_ids,
            sources: sources_for_items(rule, item_ids)
          }
        end

        def sources_for_items(rule, item_ids)
          items.select { |item| item_ids.include?(item.id) }.flat_map do |item|
            item.records.map do |record|
              key = record.main_key
              if variables.key?(key)
                variables[key].fact.location
              else
                fixed[rule][key]&.source
              end
            end
          end.compact.uniq
        end

        def conflicts(rule)
          alias_conflicts(rule) + occupation_conflicts(rule)
        end

        # How the backup column change between the two mappings moves a value,
        # so the user can see which pending cells become implicated.
        def backup_change_impact
          items.flat_map do |item|
            item.records.filter_map do |record|
              old_readout = fixed[:old][record.main_key]
              new_readout = fixed[:new][record.main_key]
              next unless old_readout.source != new_readout.source || old_readout.value != new_readout.value
              next unless old_readout.detail.to_s.start_with?("backup") || new_readout.detail.to_s.start_with?("backup")

              {
                item: item.id,
                cell: record.main_key,
                old: old_readout.to_h,
                new: new_readout.to_h,
                pending_cells: variables.keys
              }
            end
          end
        end

        # When each mapping works on its own but no completion is shared, show
        # which raw candidate each pending cell must take under either rule.
        def incompatibility
          return nil if simultaneously_feasible? || !feasible_old? || !feasible_new?

          variables.keys.map do |key|
            old_raws = old_completions.map { |completion| completion.assignment[key] }.compact.uniq
            new_raws = new_completions.map { |completion| completion.assignment[key] }.compact.uniq
            variable = variables[key]
            {
              cell: key,
              old_requires: old_raws.map { |raw| MappingSwitchAudit.render_value(variable.fact, raw, old_mapping.main_mode) },
              new_requires: new_raws.map { |raw| MappingSwitchAudit.render_value(variable.fact, raw, new_mapping.main_mode) },
              shared_raws: old_raws & new_raws
            }
          end
        end

        # Pending cells without a provider candidate list, and the conclusions
        # that cannot be confirmed while they stay unresolved.
        def unconfirmed
          blockers.map do |blocker|
            blocked = []
            blocked << "feasible_old" if blocker.rule == :old && !feasible_old?
            blocked << "feasible_new" if blocker.rule == :new && !feasible_new?
            blocked << "simultaneously_feasible" unless simultaneously_feasible?
            blocker.to_h.merge(unconfirmed_conclusions: blocked.uniq)
          end
        end

        # Full cell-by-cell review of one rule's completion.
        def completion_cells(rule, completion)
          spec = spec_for(rule)
          items.flat_map do |item|
            item.records.map do |record|
              cell_entry(rule, spec, item, record, completion)
            end
          end
        end

        def cell_entry(rule, spec, item, record, completion)
          key = record.main_key
          if completion.assignment.key?(key)
            variable = variables[key]
            raw = completion.assignment[key]
            {
              item: item.id,
              cell: key,
              kind: :confirmed,
              raw: raw,
              value: MappingSwitchAudit.render_value(variable.fact, raw, spec.main_mode),
              source: variable.fact.location,
              reading: "#{spec.name}:#{spec.main_mode}"
            }
          else
            readout = fixed[rule][record.main_key]
            {
              item: item.id,
              cell: key,
              kind: readout.usable? ? :fixed : :pending,
              value: readout.value,
              source: readout.source,
              reading: readout.detail
            }
          end
        end

        def common_cells(completion)
          items.flat_map do |item|
            item.records.map do |record|
              key = record.main_key
              if completion.assignment.key?(key)
                variable = variables[key]
                raw = completion.assignment[key]
                {
                  item: item.id,
                  cell: key,
                  kind: :confirmed,
                  raw: raw,
                  old_value: MappingSwitchAudit.render_value(variable.fact, raw, old_mapping.main_mode),
                  new_value: MappingSwitchAudit.render_value(variable.fact, raw, new_mapping.main_mode),
                  source: variable.fact.location
                }
              else
                {
                  item: item.id,
                  cell: key,
                  kind: fixed[:old][key].usable? ? :fixed : :pending,
                  old_value: fixed[:old][key].value,
                  new_value: fixed[:new][key].value,
                  source: fixed[:old][key].source
                }
              end
            end
          end
        end

        def completion_hash(rule, completion)
          return nil unless completion

          completion.to_h.merge(cells: completion_cells(rule, completion))
        end

        def common_completion_hash
          completion = common_completions.first
          return nil unless completion

          completion.to_h.merge(cells: common_cells(completion))
        end

        def to_h
          {
            unit: unit,
            feasible_old: feasible_old?,
            feasible_new: feasible_new?,
            simultaneously_feasible: simultaneously_feasible?,
            pending_cells: pending_cells,
            blockers: blockers.map(&:to_h),
            unconfirmed: unconfirmed,
            variables: variables.values.map(&:to_h),
            old_completion: completion_hash(:old, old_completions.first),
            new_completion: completion_hash(:new, new_completions.first),
            common_completion: common_completion_hash,
            old_conflicts: conflicts(:old),
            new_conflicts: conflicts(:new),
            backup_change_impact: backup_change_impact,
            incompatibility: incompatibility
          }
        end
      end

      # Full report across every audited unit.
      class Report
        attr_reader :unit_reports, :old_mapping, :new_mapping

        def initialize(unit_reports:, old_mapping:, new_mapping:)
          @unit_reports = unit_reports
          @old_mapping = old_mapping
          @new_mapping = new_mapping
        end

        def feasible_old?
          unit_reports.all?(&:feasible_old?)
        end

        def feasible_new?
          unit_reports.all?(&:feasible_new?)
        end

        def simultaneously_feasible?
          unit_reports.all?(&:simultaneously_feasible?)
        end

        def for_unit(unit)
          unit_reports.find { |report| report.unit == unit }
        end

        def to_h
          {
            feasible_old: feasible_old?,
            feasible_new: feasible_new?,
            simultaneously_feasible: simultaneously_feasible?,
            units: unit_reports.map(&:to_h)
          }
        end
      end
    end
  end
end
