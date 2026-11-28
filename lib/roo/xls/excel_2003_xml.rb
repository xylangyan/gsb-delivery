require 'date'
require 'base64'
require 'nokogiri'
require 'tmpdir'

class Roo::Excel2003XML < Roo::Base
  require_relative 'excel_2003_xml/grid_layout'
  # initialization and opening of a spreadsheet file
  # values for packed: :zip
  def initialize(filename, options = {})
    packed = options[:packed]
    file_warning = options[:file_warning] || :error

    Dir.mktmpdir do |tmpdir|
      filename = download_uri(filename, tmpdir) if uri?(filename)
      filename = unzip(filename, tmpdir) if packed == :zip

      file_type_check(filename, '.xml', 'an Excel 2003 XML', file_warning)
      @filename = filename
      unless File.file?(@filename)
        raise IOError, "file #{@filename} does not exist"
      end
      @doc = ::Roo::Utils.load_xml(@filename)
    end
    namespace = @doc.namespaces.select { |_, urn| urn == 'urn:schemas-microsoft-com:office:spreadsheet' }.keys.last
    @namespace = (namespace.nil? || namespace.empty?) ? 'ss' : namespace.split(':').last
    super(filename, options)
    @formula = {}
    @formula_meta = {}
    @style = {}
    @style_defaults = Hash.new { |h, k| h[k] = [] }
    @style_definitions = {}
    @layout_status = {}
    @layout_errors = {}
    @layout_alternatives = {}
    @ambiguous_cells = {}
    @merged_anchors = {}
    @layout_context = {}
    read_styles
  end

  # Returns the content of a spreadsheet-cell.
  # (1,1) is the upper left corner.
  # (1,1), (1,'A'), ('A',1), ('a',1) all refers to the
  # cell at the first line and first row.
  def cell(row, col, sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    row, col = normalize(row, col)
    if celltype(row, col, sheet) == :date
      yyyy, mm, dd = @cell[sheet][[row, col]].split('-')
      return Date.new(yyyy.to_i, mm.to_i, dd.to_i)
    end
    @cell[sheet][[row, col]]
  end

  # Returns the formula at (row,col).
  # Returns nil if there is no formula.
  # The method #formula? checks if there is a formula.
  def formula(row, col, sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    row, col = normalize(row, col)
    @formula[sheet][[row, col]]
  end
  alias_method :formula?, :formula

  # Traceable origin of a formula: the original formula text, its anchor
  # coordinate, the resolved A1 ranges and every merged block intersecting
  # them. Works without a cached <Data> value; no calculation is performed.
  def formula_origin(row, col, sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    row, col = normalize(row, col)
    @formula_meta[sheet][[row, col]]
  end

  # :unique   - every cell coordinate is determined by the source table
  # :ambiguous - several legal layouts exist; see #ambiguous_cells and
  #              #layout_alternatives
  # :invalid  - no legal layout exists; see #layout_errors
  def layout_status(sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    @layout_status[sheet]
  end

  # Human-readable descriptions of the cells or merged declarations that
  # make a sheet impossible to lay out.
  def layout_errors(sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    @layout_errors[sheet]
  end

  # Coordinates whose column cannot be determined uniquely. Each entry lists
  # the competing coordinates so the two placements can be cross-checked.
  def ambiguous_cells(sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    @ambiguous_cells[sheet] ||= build_ambiguous_cells(sheet)
  end

  # True when the coordinate of a real cell is fixed across every legal
  # layout. Contested coordinates are never fed into the cell store.
  def confirmed?(row, col, sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    row, col = normalize(row, col)
    @cell[sheet].key?([row, col]) || @formula[sheet].key?([row, col])
  end

  # All competing full layouts, as arrays of [label, coordinate] pairs.
  def layout_alternatives(sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    @layout_alternatives[sheet] ||= build_layout_alternatives(sheet)
  end

  # Merged blocks confirmed by the source table.
  def merged_anchors(sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    @merged_anchors[sheet]
  end

  class Font
    attr_accessor :bold, :italic, :underline, :color, :name, :size

    def bold?
      @bold == '1'
    end

    def italic?
      @italic == '1'
    end

    def underline?
      @underline != nil
    end
  end

  # Given a cell, return the cell's style
  def font(row, col, sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    row, col = normalize(row, col)
    style_name = @style[sheet][[row, col]] || @style_defaults[sheet][col - 1] || 'Default'
    @style_definitions[style_name]
  end

  # returns the type of a cell:
  # * :float
  # * :string
  # * :date
  # * :percentage
  # * :formula
  # * :time
  # * :datetime
  def celltype(row, col, sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    row, col = normalize(row, col)
    if @formula[sheet][[row, col]]
      return :formula
    else
      @cell_type[sheet][[row, col]]
    end
  end

  def sheets
    @doc.xpath("/#{@namespace}:Workbook/#{@namespace}:Worksheet").map do |sheet|
      sheet["#{@namespace}:Name"]
    end
  end

  # version of the openoffice document
  # at 2007 this is always "1.0"
  def officeversion
    oo_version
    @officeversion
  end

  # shows the internal representation of all cells
  # mainly for debugging purposes
  def to_s(sheet = nil)
    sheet ||= @default_sheet
    read_cells(sheet)
    @cell[sheet].inspect
  end

  # save spreadsheet
  def save #:nodoc:
    42
  end

  # returns each formula in the selected sheet as an array of elements
  # [row, col, formula]
  def formulas(sheet = nil)
    theformulas = []
    sheet ||= @default_sheet
    read_cells(sheet)
    return theformulas if first_row(sheet).nil?

    first_row(sheet).upto(last_row(sheet)) do|row|
      first_column(sheet).upto(last_column(sheet)) do|col|
        if formula?(row, col, sheet)
          f = [row, col, formula(row, col, sheet)]
          theformulas << f
        end
      end
    end
    theformulas
  end

  private

  # read the version of the OO-Version
  def oo_version
    @doc.find("//*[local-name()='document-content']").each do |office|
      @officeversion = office['version']
    end
  end

  # helper function to set the internal representation of cells
  def set_cell_values(sheet, x, y, i, v, value_type, formula, _table_cell, str_v, style_name)
    key = [y, x + i]
    @cell_type[sheet] = {} unless @cell_type[sheet]
    @cell_type[sheet][key] = value_type
    @formula[sheet] = {} unless @formula[sheet]
    @formula[sheet][key] = formula  if formula
    @cell[sheet]    = {} unless @cell[sheet]
    @style[sheet] = {} unless @style[sheet]
    @style[sheet][key] = style_name
    @cell[sheet][key] =
      case @cell_type[sheet][key]
      when :float
        v.to_f
      when :string
        str_v
      when :datetime
        DateTime.parse(v)
      when :percentage
        v.to_f
      # when :time
      #   hms = v.split(':')
      #   hms[0].to_i*3600 + hms[1].to_i*60 + hms[2].to_i
      else
        v
      end
  end

  # read all cells in the selected sheet
  #--
  # the following construct means '4 blanks'
  # some content <text:s text:c="3"/>
  #++
  def read_cells(sheet = nil)
    sheet ||= @default_sheet
    validate_sheet!(sheet)
    return if @cells_read[sheet]
    sheet_found = false

    @doc.xpath(worksheet_xpath(sheet)).each do |ws|
      sheet_found = true
      column_styles = read_column_styles(ws)
      elements, row_styles = extract_elements(ws)
      result = GridLayout.resolve(elements)
      store_layout(sheet, result, elements, column_styles, row_styles)
    end
    unless sheet_found
      raise RangeError, "Unable to find sheet #{sheet} for reading"
    end
    @cells_read[sheet] = true
  end

  def worksheet_xpath(sheet)
    "/#{@namespace}:Workbook/#{@namespace}:Worksheet" \
      "[@#{@namespace}:Name='#{sheet}']"
  end

  def read_column_styles(worksheet)
    column_styles = {}
    col = 1
    worksheet.xpath("./#{@namespace}:Table/#{@namespace}:Column").each do |c|
      skip_to_col = c["#{@namespace}:Index"].to_i
      col = skip_to_col if skip_to_col > 0
      col_style_name = c["#{@namespace}:StyleID"]
      column_styles[col] = col_style_name unless col_style_name.nil?
      col += 1
    end
    column_styles
  end

  # Builds the flat list of layout elements while keeping the explicit row
  # coordinates (ss:Index) and the original Cell order inside each row.
  def extract_elements(worksheet)
    elements = []
    row_styles = {}
    row = 1
    ordinal = 0
    worksheet.xpath("./#{@namespace}:Table/#{@namespace}:Row").each do |r|
      skip_to_row = r["#{@namespace}:Index"].to_i
      row = skip_to_row if skip_to_row > 0
      row_styles[row] = r["#{@namespace}:StyleID"]

      r.xpath("./#{@namespace}:Cell").each do |cell_node|
        ordinal += 1
        elements << build_element(cell_node, row, ordinal)
      end
      row += r["#{@namespace}:Span"].to_i + 1
    end
    [elements, row_styles]
  end

  def build_element(cell_node, row, ordinal)
    explicit_index = cell_node["#{@namespace}:Index"]
    {
      id: cell_node.object_id,
      node: cell_node,
      row: row,
      ordinal: ordinal,
      index: explicit_index ? explicit_index.to_i : nil,
      across: integer_attribute(cell_node, 'MergeAcross'),
      down: integer_attribute(cell_node, 'MergeDown'),
      blank: blank_placeholder?(cell_node),
      label: "row #{row}, cell ##{ordinal}"
    }
  end

  def integer_attribute(node, name)
    value = node["#{@namespace}:#{name}"]
    value ? value.to_i : 0
  end

  # A Cell without a single attribute and without any content may be a
  # placeholder retained for a merged column; every other Cell is real.
  def blank_placeholder?(cell_node)
    cell_node.attributes.empty? &&
      cell_node.element_children.empty? &&
      cell_node.content.strip.empty?
  end

  def store_layout(sheet, result, elements, column_styles, row_styles)
    initialize_sheet_stores(sheet)
    @layout_status[sheet] = result.status
    @layout_errors[sheet] = result.errors
    @layout_context[sheet] = {
      result: result,
      elements: elements,
      column_styles: column_styles,
      row_styles: row_styles
    }
    return if result.status == :invalid

    solution = result.solutions.first
    store_merged_anchors(sheet, result.solutions, solution)
    if result.status == :unique
      store_unique_solution(sheet, solution, elements, column_styles, row_styles)
    else
      store_contested_solution(sheet, result, elements, solution,
                               column_styles, row_styles)
    end
  end

  def store_merged_anchors(sheet, solutions, solution)
    confirmed_anchor_ids = confirmed_anchors(solutions)
    @merged_anchors[sheet] = solution.anchors
                                      .select do |anchor|
                                        confirmed_anchor_ids.include?(anchor.element_id)
                                      end
                                      .map(&:dup)
  end

  def store_unique_solution(sheet, solution, elements, column_styles, row_styles)
    elements.each do |element|
      next if solution.placeholder?(element[:id])

      store_element(sheet, element, solution.column_of(element[:id]),
                    column_styles, row_styles)
    end
  end

  def store_contested_solution(sheet, result, elements, solution,
                               column_styles, row_styles)
    contested = contested_columns(result.solutions)
    elements.each do |element|
      next if solution.placeholder?(element[:id])

      column = solution.column_of(element[:id])
      next if contested[element[:id]]

      store_element(sheet, element, column, column_styles, row_styles)
    end
  end

  def build_ambiguous_cells(sheet)
    context = @layout_context[sheet]
    result = context[:result]
    elements = context[:elements]
    contested = contested_columns(result.solutions)
    elements_by_id = elements.each_with_object({}) { |e, h| h[e[:id]] = e }
    contested.keys.map do |element_id|
      element = elements_by_id[element_id]
      {
        label: element[:label],
        row: element[:row],
        content: cell_text(element[:node]),
        formula: cell_formula(element[:node]),
        alternatives: ambiguous_alternatives(element, result.solutions)
      }
    end
  end

  def build_layout_alternatives(sheet)
    context = @layout_context[sheet]
    build_alternatives(context[:result].solutions, context[:elements])
  end

  def initialize_sheet_stores(sheet)
    @cell[sheet] = {}
    @cell_type[sheet] = {}
    @formula[sheet] = {}
    @formula_meta[sheet] = {}
    @style[sheet] = {}
    @ambiguous_cells.delete(sheet)
    @layout_alternatives.delete(sheet)
    @merged_anchors[sheet] = []
    @layout_errors[sheet] = []
  end

  def contested_columns(solutions)
    solutions.each_with_object({}) do |solution, contested|
      solution.placements.each do |element_id, column|
        contested[element_id] ||= []
        contested[element_id] << column
      end
    end.reject { |_, columns| columns.uniq.one? }
  end

  # A merged block is only trustworthy when it keeps the exact same range in
  # every legal layout.
  def confirmed_anchors(solutions)
    rects_by_id = solutions.each_with_object(Hash.new { |h, k| h[k] = [] }) do |solution, memo|
      solution.anchors.each { |anchor| memo[anchor.element_id] << anchor.rect }
    end
    rects_by_id.select { |_, rects| rects.uniq.one? }.keys
  end

  def ambiguous_alternatives(element, solutions)
    solutions.map do |solution|
      column = solution.column_of(element[:id])
      coordinate = GridLayout.coordinate(element[:row], column)
      entry = {
        coordinate: coordinate,
        mode: solution.placeholder?(element[:id]) ? :placeholder : :real
      }
      formula = cell_formula(element[:node])
      if formula
        ranges = resolve_r1c1_ranges(formula, element[:row], column)
        entry[:formula] = formula
        entry[:ranges] = ranges.map { |range| range[:ref] }
        entry[:intersections] = formula_intersections(ranges, solution.anchors)
      end
      entry
    end
  end

  def build_alternatives(solutions, elements)
    elements_by_id = elements.each_with_object({}) { |e, h| h[e[:id]] = e }
    solutions.map do |solution|
      {
        placements: solution.placements
                         .sort_by { |element_id, _| elements_by_id[element_id][:ordinal] }
                         .map do |element_id, column|
                           element = elements_by_id[element_id]
                           {
                             label: element[:label],
                             coordinate: GridLayout.coordinate(element[:row], column),
                             mode: solution.placeholder?(element_id) ? :placeholder : :real
                           }
                         end,
        anchors: solution.anchors.map do |anchor|
          { anchor: anchor.anchor_ref, range: anchor.range_ref }
        end
      }
    end
  end

  def store_element(sheet, element, column, column_styles, row_styles)
    cell_node = element[:node]
    row = element[:row]
    style_name = cell_node["#{@namespace}:StyleID"] ||
                 row_styles[row] || column_styles[column]
    data = cell_node.at_xpath("./#{@namespace}:Data")
    formula = cell_formula(cell_node, data)
    if data
      store_data_cell(sheet, row, column, data, formula, style_name)
    elsif formula
      store_formula_only(sheet, row, column, formula, style_name)
    end
    store_formula_meta(sheet, row, column, formula) if formula
  end

  # Formula attributes live on the Cell element (ss:Formula); older writers
  # occasionally put them on Data. OpenOffice prefixes the value with oooc:.
  def cell_formula(cell_node, data = cell_node.at_xpath("./#{@namespace}:Data"))
    raw = cell_node["#{@namespace}:Formula"] || data&.[]('Formula')
    return nil unless raw

    raw.sub(/\Aoooc:/, '')
  end

  def store_data_cell(sheet, row, column, data, formula, style_name)
    value_type = data["#{@namespace}:Type"].downcase.to_sym
    v = data.content
    str_v = v
    case value_type
    when :number
      v = v.to_f
      value_type = :float
    when :datetime
      v, value_type = normalize_datetime(v)
    when :boolean
      v = data['boolean-value']
    end
    set_cell_values(sheet, column, row, 0, v, value_type, formula, data, str_v, style_name)
  end

  def normalize_datetime(value)
    if value =~ /^1899-12-31T(\d{2}:\d{2}:\d{2})/
      [Regexp.last_match[1], :time]
    elsif value =~ /([^T]+)T00:00:00.000/
      [Regexp.last_match[1], :date]
    else
      [value, :datetime]
    end
  end

  def store_formula_only(sheet, row, column, formula, style_name)
    @formula[sheet][[row, column]] = formula
    @style[sheet][[row, column]] = style_name
  end

  def cell_text(cell_node)
    data = cell_node.at_xpath("./#{@namespace}:Data")
    data ? data.content : nil
  end

  def store_formula_meta(sheet, row, column, formula)
    ranges = resolve_r1c1_ranges(formula, row, column)
    @formula_meta[sheet][[row, column]] = {
      formula: formula,
      origin: GridLayout.coordinate(row, column),
      ranges: ranges.map { |range| range[:ref] },
      intersections: formula_intersections(ranges, @merged_anchors[sheet])
    }
  end

  REFERENCE = /(R(?:\[-?\d+\]|\d+)?)(C(?:\[-?\d+\]|\d+)?)/
  RANGE_RE = /#{REFERENCE}(?::#{REFERENCE})?/

  def resolve_r1c1_ranges(formula, origin_row, origin_col)
    formula.to_s.scan(RANGE_RE).map do |match|
      refs = match.compact.each_slice(2).map do |row_token, col_token|
        [resolve_rc_token(row_token, origin_row),
         resolve_rc_token(col_token, origin_col)]
      end
      from = refs.first
      to = refs.last
      { rect: [from, to], ref: range_ref([from, to]) }
    end
  end

  def resolve_rc_token(token, origin)
    body = token[1..]
    return origin if body.empty?
    return origin + body[1..-2].to_i if body.start_with?('[')

    body.to_i
  end

  def formula_intersections(ranges, anchors)
    ranges.flat_map do |range|
      anchors.map do |anchor|
        intersection = GridLayout.intersection(
          expand_rect(range[:rect]), anchor.rect
        )
        next unless intersection

        {
          anchor: anchor.anchor_ref,
          merged_range: anchor.range_ref,
          range: range[:ref],
          intersection: intersection
        }
      end.compact
    end
  end

  def expand_rect(pair)
    from, to = pair
    [from.first, from.last, to.first, to.last]
  end

  def range_ref(rect_pair)
    from, to = rect_pair
    start = GridLayout.coordinate(from.first, from.last)
    finish = GridLayout.coordinate(to.first, to.last)
    start == finish ? start : "#{start}:#{finish}"
  end

  def read_styles
    @doc.xpath("/#{@namespace}:Workbook/#{@namespace}:Styles/#{@namespace}:Style").each do |style|
      style_id = style["#{@namespace}:ID"]
      font = style.at_xpath("./#{@namespace}:Font")
      unless font.nil?
        @style_definitions[style_id] = Roo::Excel2003XML::Font.new
        @style_definitions[style_id].bold      = font["#{@namespace}:Bold"]
        @style_definitions[style_id].italic    = font["#{@namespace}:Italic"]
        @style_definitions[style_id].underline = font["#{@namespace}:Underline"]
        @style_definitions[style_id].color     = font["#{@namespace}:Color"]
        @style_definitions[style_id].name      = font["#{@namespace}:FontName"]
        @style_definitions[style_id].size      = font["#{@namespace}:Size"]
      end
    end
  end

  A_ROO_TYPE = {
    'float'      => :float,
    'string'     => :string,
    'date'       => :date,
    'percentage' => :percentage,
    'time'       => :time
  }

  def self.oo_type_2_roo_type(ootype)
    A_ROO_TYPE[ootype]
  end

  # helper method to convert compressed spaces and other elements within
  # an text into a string
  def children_to_string(children)
    result = ''
    children.each do|child|
      if child.text?
        result = result + child.content
      else
        if child.name == 's'
          compressed_spaces = child['c'].to_i
          # no explicit number means a count of 1:
          if compressed_spaces == 0
            compressed_spaces = 1
          end
          result = result + ' ' * compressed_spaces
        else
          result = result + child.content
        end
      end
    end
    result
  end
end # class
