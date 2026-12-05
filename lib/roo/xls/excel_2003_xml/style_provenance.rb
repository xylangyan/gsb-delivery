class Roo::Excel2003XML < Roo::Base
  # Resolves effective style marks from a cell, row, column or Default
  # style, following explicit Parent links. Registrations stay sparse: row
  # and column styles are not expanded into a full sheet rectangle.
  module StyleProvenance
    MARKS = {
      'Bold' => :bold,
      'Italic' => :italic,
      'Underline' => :underline,
      'Color' => :color,
      'FontName' => :name,
      'Size' => :size
    }.freeze

    DEFAULT_FALLBACK_MARKS = %w[Bold Italic].freeze

    SPREADSHEET_NS = 'urn:schemas-microsoft-com:office:spreadsheet'.freeze

    # A resolved mark and the declaration that supplied it.
    Value = Struct.new(:value, :style_id, :via_parent, :fallback, keyword_init: true) do
      def true?
        value == '1' || value == true
      end
    end

    # The style chosen for a coordinate, plus the evidence that chose it.
    Selection = Struct.new(:row, :column, :sheet, :style_id, :origin, :evidence_cell,
                           :covered, :merge, :marks, :registrations, keyword_init: true)

    # A declaration at a coordinate. has_data matters because an empty cell
    # with an explicit StyleID is still an explicit declaration.
    Registration = Struct.new(:row, :column, :style_id, :kind, :has_data, :merge, keyword_init: true)

    # One proposed declaration change.
    StyleChange = Struct.new(:operation, :style_id, :mark, :value, :row, :column,
                             :parent, :marks, keyword_init: true)

    # Previews keep changes separate from the source document.
    Preview = Struct.new(:mark_overrides, :cell_styles, :new_styles, keyword_init: true)

    def self.set_mark(style_id, mark, value)
      StyleChange.new(operation: :set_mark, style_id: style_id, mark: mark.to_s, value: value.to_s)
    end

    def self.set_cell_style(row, column, style_id)
      StyleChange.new(operation: :set_cell_style, row: row, column: column, style_id: style_id)
    end

    def self.new_style(style_id, parent: nil, marks: {})
      StyleChange.new(operation: :new_style, style_id: style_id, parent: parent,
                      marks: marks.each_with_object({}) { |(key, value), copy| copy[key.to_s] = value.to_s })
    end

    def font_for(row, col, sheet = nil)
      selection = style_selection(row, col, sheet)
      materialize_font(selection.style_id)
    end

    def style_selection(row, col, sheet = nil)
      sheet ||= @default_sheet
      read_cells(sheet)
      row, col = normalize(row, col)
      anchor_row, anchor_col, registration, evidence = style_evidence(sheet, row, col)
      style_id = registration.style_id || 'Default'
      Selection.new(
        row: anchor_row, column: anchor_col, sheet: sheet, style_id: style_id,
        origin: registration.kind, evidence_cell: [anchor_row, anchor_col],
        covered: evidence == :merge_anchor, merge: registration.merge,
        marks: resolved_marks(style_id),
        registrations: registry_registrations(sheet, anchor_row, anchor_col)
      )
    end

    def style_audit(row, col, sheet = nil)
      selection = style_selection(row, col, sheet)
      {
        sheet: selection.sheet,
        row: row,
        column: col,
        style_id: selection.style_id,
        origin: selection.origin,
        evidence_cell: selection.evidence_cell,
        covered: selection.covered,
        marks: report_marks(selection.marks)
      }
    end

    def style_audit_range(first_row, first_col, last_row, last_col, sheet = nil)
      style_positions(first_row, first_col, last_row, last_col, sheet).map do |row, col|
        style_audit(row, col, sheet)
      end
    end

    def style_registration(sheet, row, col)
      style_registry(sheet)
      registry_registrations(sheet, row, col)
    end

    # Compares the selected styles before and after a set of changes. Only
    # coordinates in the requested range are evaluated.
    def style_impact(first_row, first_col, last_row, last_col, changes, sheet = nil)
      sheet ||= @default_sheet
      read_cells(sheet)
      preview = build_preview(changes)
      style_positions(first_row, first_col, last_row, last_col, sheet).map do |row, col|
        style_impact_entry(sheet, row, col, preview)
      end
    end

    def style_impact_cells(first_row, first_col, last_row, last_col, changes, sheet = nil)
      style_impact(first_row, first_col, last_row, last_col, changes, sheet).select { |entry| entry[:affected] }
    end

    # Evaluates one candidate change set against all confirmations.
    def style_plan(confirmations, changes, sheet = nil)
      sheet ||= @default_sheet
      read_cells(sheet)
      preview = build_preview(changes)
      confirmations = normalize_confirmations(confirmations)
      results = confirmations.map do |confirmation|
        style_confirmation(sheet, preview, confirmation)
      end
      {
        changes: changes.map { |change| change_report(change) },
        confirmations: results.map { |result| [result[:name], result] }.to_h,
        met: results.all? { |result| result[:met] }
      }
    end

    # Evaluates candidate plans in order and returns the first that meets
    # every confirmation. A candidate is an array of StyleChange objects.
    def style_delivery_plan(confirmations, candidates, sheet = nil)
      sheet ||= @default_sheet
      read_cells(sheet)
      candidates = [candidates] if candidates.all? { |candidate| candidate.is_a?(StyleChange) }
      plans = candidates.each_with_index.map do |changes, index|
        style_plan(confirmations, changes, sheet).merge(index: index, changes_sent: changes)
      end
      selected = plans.index { |plan| plan[:met] }
      {
        selected: selected,
        met: !selected.nil?,
        plan: selected && plans[selected],
        plans: plans
      }
    end

    # Declarations that a plan must touch, in source order.
    def style_patch(changes)
      changes.group_by(&:operation).each_with_object({ styles: [], cells: [], new_styles: [] }) do |(operation, grouped), patch|
        case operation
        when :set_mark
          grouped.each { |change| patch[:styles] << set_mark_patch(change) }
        when :set_cell_style
          grouped.each { |change| patch[:cells] << set_cell_patch(change) }
        when :new_style
          grouped.each { |change| patch[:new_styles] << new_style_patch(change) }
        end
      end
    end

    # Applies a set of changes to the in-memory XML and records both the
    # previous and resulting effective values as versions.
    def style_apply(changes, sheet = nil, label = nil)
      sheet ||= @default_sheet
      read_cells(sheet)
      record_baseline_version(sheet)
      changes.each { |change| apply_change(change, sheet) }
      invalidate_style_caches
      read_cells(sheet)
      @style_versions << {
        label: label || "revision #{@style_versions.length}",
        changes: changes.map { |change| change_report(change) },
        snapshot: style_snapshot(sheet)
      }
      @style_versions.last
    end

    def style_versions
      @style_versions ||= []
    end

    def style_at_version(index, row, col, sheet = nil)
      version = style_versions.fetch(index)
      snapshot = version[:snapshot]
      style_id = snapshot[:cells][[row, col]] ||
                 snapshot[:rows][row] || snapshot[:columns][col] || 'Default'
      style_marks_at_version(snapshot, style_id)
    end

    # Captures the declaration state without expanding style rectangles.
    def style_snapshot(sheet = nil)
      sheet ||= @default_sheet
      read_cells(sheet)
      {
        styles: style_snapshot_styles,
        rows: style_registry(sheet)[:rows].dup,
        columns: style_registry(sheet)[:columns].dup,
        cells: style_snapshot_cells(sheet)
      }
    end

    def style_snapshot_styles
      styles = {}
      @doc.xpath("/#{@namespace}:Workbook/#{@namespace}:Styles/#{@namespace}:Style").each do |node|
        styles[node["#{@namespace}:ID"]] = style_snapshot_node(node)
      end
      styles
    end

    def style_snapshot_node(node)
      {
        parent: node["#{@namespace}:Parent"],
        font: style_snapshot_font(node)
      }
    end

    def style_snapshot_font(node)
      font = node.at_xpath("./#{@namespace}:Font")
      return {} unless font

      MARKS.each_key.each_with_object({}) do |attribute, marks|
        attr = font.attribute_with_ns(attribute, spreadsheet_namespace)
        marks[attribute] = attr.value if attr
      end
    end

    def style_snapshot_cells(sheet)
      style_registry(sheet)[:cells].each_with_object({}) do |((row, col), registration), snapshot|
        snapshot[[row, col]] = registration.style_id if registration.style_id
      end
    end

    def style_marks_at_version(snapshot, style_id)
      marks = MARKS.each_key.each_with_object({}) do |attribute, result|
        result[attribute] = snapshot_mark(snapshot, style_id, attribute)
      end
      { style_id: style_id, origin: nil,
        marks: marks.each_with_object({}) do |(attribute, value), report|
          report[MARKS[attribute]] = { value: value.value, effective: value.true?,
                                       style_id: value.style_id, source: mark_source(value) }
        end }
    end

    def snapshot_mark(snapshot, style_id, attribute)
      seen = []
      current = style_id
      via_parent = false
      while current && !seen.include?(current)
        seen << current
        node = snapshot[:styles][current]
        break unless node

        if node[:font].key?(attribute)
          return Value.new(value: node[:font][attribute], style_id: current,
                           via_parent: via_parent, fallback: false)
        end
        current = node[:parent]
        via_parent = true
      end
      snapshot_default_mark(snapshot, attribute)
    end

    def snapshot_default_mark(snapshot, attribute)
      node = snapshot[:styles]['Default']
      value = node && node[:font][attribute]
      return Value.new(value: value, style_id: 'Default', via_parent: false, fallback: true) if value

      Value.new(value: nil, style_id: nil, via_parent: false, fallback: false)
    end

    def style_registry(sheet)
      @style_registry ||= {}
      @style_registry[sheet] ||= read_style_registry(sheet)
    end

    def read_style_registry(sheet)
      registry = { cells: {}, rows: {}, columns: {}, merges: {} }
      worksheet = worksheet_node(sheet)
      return registry unless worksheet

      collect_row_registrations(registry, worksheet)
      collect_column_registrations(registry, worksheet)
      registry
    end

    def worksheet_node(sheet)
      @doc.xpath(
        "/#{@namespace}:Workbook/#{@namespace}:Worksheet[@#{@namespace}:Name='#{sheet}']"
      ).first
    end

    def collect_row_registrations(registry, worksheet)
      row_number = 1
      worksheet.xpath("./#{@namespace}:Table/#{@namespace}:Row").each do |row_node|
        index = row_node["#{@namespace}:Index"].to_i
        row_number = index if index > 0
        span = row_node["#{@namespace}:Span"].to_i
        row_style = row_node["#{@namespace}:StyleID"]
        0.upto(span) do |offset|
          registry[:rows][row_number + offset] ||= row_style unless row_style.nil?
          collect_cell_registrations(registry, row_node, row_number + offset) if offset.zero?
        end
        row_number += span + 1
      end
    end

    def collect_cell_registrations(registry, row_node, row_number)
      column = 1
      row_node.xpath("./#{@namespace}:Cell").each do |cell_node|
        index = cell_node["#{@namespace}:Index"].to_i
        column = index if index > 0
        across = cell_node["#{@namespace}:MergeAcross"].to_i
        down = cell_node["#{@namespace}:MergeDown"].to_i
        merge = { across: across, down: down } if across > 0 || down > 0
        register_cell(registry, row_number, column, cell_node["#{@namespace}:StyleID"],
                      !cell_node.at_xpath("./#{@namespace}:Data").nil?, merge)
        column += across + 1
      end
    end

    def register_cell(registry, row, col, style_id, has_data, merge)
      registry[:cells][[row, col]] = Registration.new(
        row: row, column: col, style_id: style_id, kind: :cell,
        has_data: has_data, merge: merge
      )
      return unless merge

      (row..row + merge[:down]).each do |merged_row|
        (col..col + merge[:across]).each do |merged_col|
          next if merged_row == row && merged_col == col
          registry[:merges][[merged_row, merged_col]] = [row, col]
        end
      end
    end

    def collect_column_registrations(registry, worksheet)
      column = 1
      worksheet.xpath("./#{@namespace}:Table/#{@namespace}:Column").each do |column_node|
        index = column_node["#{@namespace}:Index"].to_i
        column = index if index > 0
        span = column_node["#{@namespace}:Span"].to_i
        style_id = column_node["#{@namespace}:StyleID"]
        unless style_id.nil?
          0.upto(span) { |offset| registry[:columns][column + offset] ||= style_id }
        end
        column += span + 1
      end
    end

    def registry_registrations(sheet, row, col)
      registry = style_registry(sheet)
      anchor = registry[:merges][[row, col]]
      return [] if anchor

      found = []
      found << registry[:cells][[row, col]] if registry[:cells][[row, col]]
      found << row_registration(registry, row) if registry[:rows][row]
      found << column_registration(registry, col) if registry[:columns][col]
      found
    end

    def row_registration(registry, row)
      Registration.new(row: row, column: nil, style_id: registry[:rows][row], kind: :row)
    end

    def column_registration(registry, col)
      Registration.new(row: nil, column: col, style_id: registry[:columns][col], kind: :column)
    end

    # Returns [row, column, registration, evidence].
    def style_evidence(sheet, row, col)
      registry = style_registry(sheet)
      anchor = registry[:merges][[row, col]]
      if anchor
        _row, _col, registration, _evidence = style_evidence(sheet, anchor[0], anchor[1])
        return [anchor[0], anchor[1], registration, :merge_anchor]
      end

      cell = registry[:cells][[row, col]]
      return [row, col, cell, :declared] if cell && !cell.style_id.nil?

      row_style = registry[:rows][row]
      return [row, col, row_registration(registry, row), :declared] if row_style

      column_style = registry[:columns][col]
      return [row, col, column_registration(registry, col), :declared] if column_style

      [row, col, Registration.new(row: row, column: col, style_id: nil, kind: :default), :derived]
    end

    def style_positions(first_row, first_col, last_row, last_col, sheet)
      sheet ||= @default_sheet
      read_cells(sheet)
      first_row, first_col = normalize(first_row, first_col)
      last_row, last_col = normalize(last_row, last_col)
      style_registry(sheet)
      positions = []
      (first_row..last_row).each do |row|
        (first_col..last_col).each { |col| positions << [row, col] }
      end
      positions
    end

    def materialize_font(style_id)
      font = Font.new
      resolved_marks(style_id).each do |attribute, value|
        font.public_send("#{MARKS[attribute]}=", value.value)
      end
      font
    end

    def resolved_marks(style_id)
      MARKS.each_key.each_with_object({}) do |attribute, marks|
        marks[attribute] = resolve_mark(style_id, attribute)
      end
    end

    def resolve_mark(style_id, attribute)
      found = find_mark(style_node_for(style_id), attribute)
      return found if found
      return Value.new(value: nil, style_id: nil, via_parent: false, fallback: false) unless
        DEFAULT_FALLBACK_MARKS.include?(attribute)
      return Value.new(value: nil, style_id: nil, via_parent: false, fallback: false) if style_id == 'Default'

      find_default_mark(attribute) ||
        Value.new(value: nil, style_id: nil, via_parent: false, fallback: false)
    end

    def find_mark(style_node, attribute, via_parent = false, seen = [])
      node = style_node
      while node
        style_id = node["#{@namespace}:ID"]
        break if seen.include?(style_id)

        seen << style_id
        font = node.at_xpath("./#{@namespace}:Font")
        attr = font && font.attribute_with_ns(attribute, spreadsheet_namespace)
        return Value.new(value: attr.value, style_id: style_id, via_parent: via_parent, fallback: false) if attr

        parent_id = node["#{@namespace}:Parent"]
        node = parent_id && style_node_for(parent_id)
        via_parent = true
      end
      nil
    end

    def find_default_mark(attribute)
      default_node = style_node_for('Default')
      found = find_mark(default_node, attribute)
      return nil unless found

      Value.new(value: found.value, style_id: 'Default', via_parent: false, fallback: true)
    end

    def style_node_for(style_id)
      return nil if style_id.nil?

      @style_nodes ||= begin
        nodes = {}
        @doc.xpath("/#{@namespace}:Workbook/#{@namespace}:Styles/#{@namespace}:Style").each do |style|
          nodes[style["#{@namespace}:ID"]] = style
        end
        nodes
      end
      @style_nodes[style_id]
    end

    def spreadsheet_namespace
      namespace = @doc.namespaces["xmlns:#{@namespace}"]
      return namespace if namespace && !namespace.empty?

      @doc.namespaces['xmlns'] || SPREADSHEET_NS
    end

    def report_marks(resolved)
      resolved.each_with_object({}) do |(attribute, value), report|
        report[MARKS[attribute]] = {
          value: value.value,
          effective: value.true?,
          style_id: value.style_id,
          source: mark_source(value)
        }
      end
    end

    def mark_source(value)
      return 'absent' if value.style_id.nil?
      return 'Default' if value.style_id == 'Default' || value.fallback

      value.via_parent ? 'Parent' : 'Explicit'
    end

    def build_preview(changes)
      preview = Preview.new(mark_overrides: {}, cell_styles: {}, new_styles: {})
      changes.each do |change|
        case change.operation
        when :set_mark
          (preview.mark_overrides[change.style_id] ||= {})[change.mark] = change.value
        when :set_cell_style
          preview.cell_styles[[change.row, change.column]] = change.style_id
        when :new_style
          preview.new_styles[change.style_id] = { parent: change.parent, marks: change.marks }
        end
      end
      preview
    end

    def style_impact_entry(sheet, row, col, preview)
      before = style_mark_values(sheet, row, col)
      after = style_mark_values(sheet, row, col, preview)
      changed = MARKS.keys.select { |attribute| before[attribute][:value] != after[attribute][:value] }
      {
        row: row,
        column: col,
        style_id: style_selection(row, col, sheet).style_id,
        affected: !changed.empty?,
        before: before,
        after: after,
        changed: changed.map { |attribute| MARKS[attribute] }
      }
    end

    def style_mark_values(sheet, row, col, preview = nil)
      style_id = preview ? preview_style_id(sheet, row, col, preview) : selected_style_id(sheet, row, col)
      marks = preview ? preview_marks(style_id, preview) : resolved_marks(style_id)
      marks.each_with_object({}) do |(attribute, value), values|
        values[attribute] = { value: value.value, effective: value.true?,
                              style_id: value.style_id, source: mark_source(value) }
      end
    end

    def selected_style_id(sheet, row, col)
      style_evidence(sheet, row, col)[2].style_id || 'Default'
    end

    def preview_style_id(sheet, row, col, preview)
      return nil unless preview
      preview.cell_styles[[row, col]] || style_evidence(sheet, row, col)[2].style_id || 'Default'
    end

    def preview_marks(style_id, preview)
      MARKS.each_key.each_with_object({}) do |attribute, marks|
        marks[attribute] = preview_mark(style_id, attribute, preview)
      end
    end

    def preview_mark(style_id, attribute, preview)
      via_parent = false
      seen = []
      while style_id && !seen.include?(style_id)
        seen << style_id
        override = preview.mark_overrides[style_id] && preview.mark_overrides[style_id][attribute]
        if override
          return Value.new(value: override, style_id: style_id, via_parent: via_parent, fallback: false)
        end

        new_style = preview.new_styles[style_id]
        if new_style && new_style[:marks].key?(attribute)
          return Value.new(value: new_style[:marks][attribute], style_id: style_id,
                           via_parent: via_parent, fallback: false)
        end

        font = style_node_for(style_id)&.at_xpath("./#{@namespace}:Font")
        attr = font && font.attribute_with_ns(attribute, spreadsheet_namespace)
        if attr
          return Value.new(value: attr.value, style_id: style_id, via_parent: via_parent, fallback: false)
        end

        next_id = new_style ? new_style[:parent] : style_node_for(style_id)["#{@namespace}:Parent"]
        style_id = next_id
        via_parent = true
      end
      default_mark(attribute, preview)
    end

    def default_mark(attribute, preview)
      override = preview.mark_overrides['Default'] && preview.mark_overrides['Default'][attribute]
      return Value.new(value: override, style_id: 'Default', via_parent: false, fallback: true) if override

      found = find_default_mark(attribute)
      found || Value.new(value: nil, style_id: nil, via_parent: false, fallback: false)
    end

    def normalize_confirmations(confirmations)
      confirmations.map do |name, selector|
        selector = selector.dup
        selector[:name] = name
        selector
      end
    end

    def style_confirmation(sheet, preview, confirmation)
      before = confirmation_cells(sheet, confirmation, nil)
      after = confirmation_cells(sheet, confirmation, preview)
      cells = before.each_with_index.map do |cell, index|
        after_cell = after[index]
        {
          row: cell[:row], column: cell[:column],
          before: cell[:value], after: after_cell[:value],
          preserved: cell[:matches] && after_cell[:matches]
        }
      end
      {
        name: confirmation[:name], mark: confirmation[:mark].to_s,
        expect: confirmation[:expect],
        met: cells.all? { |cell| confirmation_match?(cell[:after], confirmation[:expect]) },
        preserved: cells.all? { |cell| cell[:preserved] },
        cells: cells
      }
    end

    def confirmation_cells(sheet, confirmation, preview)
      confirmation_positions(sheet, confirmation).map do |row, col|
        values = style_mark_values(sheet, row, col, preview)
        value = values[confirmation[:mark].to_s]
        { row: row, column: col, value: value,
          matches: confirmation_match?(value, confirmation[:expect]) }
      end
    end

    def confirmation_positions(sheet, confirmation)
      return confirmation[:cells] if confirmation[:cells]

      if confirmation[:first_row]
        return style_positions(confirmation[:first_row], confirmation[:first_col],
                               confirmation[:last_row] || confirmation[:first_row],
                               confirmation[:last_col] || confirmation[:first_col], sheet)
      end

      style_positions(confirmation[:row], confirmation[:column],
                      confirmation[:row], confirmation[:column], sheet)
    end

    def confirmation_match?(value, expected)
      return false if value.nil?

      case expected
      when true then value[:effective]
      when false then !value[:effective]
      else value[:value] == expected.to_s
      end
    end

    def change_report(change)
      { operation: change.operation, style_id: change.style_id, mark: change.mark,
        value: change.value, row: change.row, column: change.column,
        parent: change.parent, marks: change.marks }
    end

    def set_mark_patch(change)
      { style_id: change.style_id, attribute: change.mark, value: change.value }
    end

    def set_cell_patch(change)
      { row: change.row, column: change.column, style_id: change.style_id }
    end

    def new_style_patch(change)
      { style_id: change.style_id, parent: change.parent, marks: change.marks }
    end

    def record_baseline_version(sheet)
      return if style_versions.any?

      @style_versions << { label: 'original', changes: [], snapshot: style_snapshot(sheet) }
    end

    def invalidate_style_caches
      @style_registry = nil
      @style_nodes = nil
    end

    def apply_change(change, sheet)
      case change.operation
      when :set_mark then apply_mark(change)
      when :set_cell_style then apply_cell_style(change, sheet)
      when :new_style then apply_new_style(change)
      end
    end

    def apply_mark(change)
      style = style_node_for(change.style_id)
      raise ArgumentError, "unknown style #{change.style_id}" unless style

      font = style.at_xpath("./#{@namespace}:Font")
      font ||= create_child(style, 'Font')
      set_spreadsheet_attribute(font, change.mark, change.value)
    end

    def apply_cell_style(change, sheet)
      cell = worksheet_cell(sheet, change.row, change.column)
      raise ArgumentError, "cell #{change.row},#{change.column} is not declared" unless cell

      set_spreadsheet_attribute(cell, 'StyleID', change.style_id)
    end

    def apply_new_style(change)
      styles = @doc.xpath("/#{@namespace}:Workbook/#{@namespace}:Styles").first
      style = create_child(styles, 'Style')
      set_spreadsheet_attribute(style, 'ID', change.style_id)
      set_spreadsheet_attribute(style, 'Parent', change.parent) if change.parent
      return if change.marks.empty?

      font = create_child(style, 'Font')
      change.marks.each { |attribute, value| set_spreadsheet_attribute(font, attribute, value) }
    end

    def worksheet_cell(sheet, row, col)
      worksheet = worksheet_node(sheet)
      row_number = 1
      worksheet.xpath("./#{@namespace}:Table/#{@namespace}:Row").each do |row_node|
        index = row_node["#{@namespace}:Index"].to_i
        row_number = index if index > 0
        span = row_node["#{@namespace}:Span"].to_i
        return find_cell(row_node, row, col) if row_number == row
        row_number += span + 1
      end
      nil
    end

    def find_cell(row_node, row, col)
      column = 1
      row_node.xpath("./#{@namespace}:Cell").each do |cell_node|
        index = cell_node["#{@namespace}:Index"].to_i
        column = index if index > 0
        return cell_node if column == col
        column += cell_node["#{@namespace}:MergeAcross"].to_i + 1
      end
      nil
    end

    def create_child(parent, name)
      child = Nokogiri::XML::Node.new(name, @doc)
      child.namespace = parent.namespace
      parent.add_child(child)
      child
    end

    def set_spreadsheet_attribute(node, name, value)
      node["#{@namespace}:#{name}"] = value
    end
  end
end
