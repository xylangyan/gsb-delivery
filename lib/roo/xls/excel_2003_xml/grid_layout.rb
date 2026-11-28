class Roo::Excel2003XML
  # Resolves the absolute coordinates of the <Cell> elements inside an
  # Excel 2003 SpreadsheetML table.
  #
  # SpreadsheetML only writes ss:Index when a cell is not adjacent to its
  # predecessor; the remaining cells are positioned implicitly in document
  # order. A Cell without any attribute and without any content may either be
  # a real blank cell or a placeholder kept for a column covered by a merged
  # block, so the implicit layout is solved as a constraint problem:
  #
  # * explicit ss:Index coordinates are fixed;
  # * an attribute-/content-less Cell only acts as a placeholder when the
  #   current column is covered by an earlier merged block, and it consumes
  #   exactly that one column;
  # * every other Cell lands on the next column not covered by a merged block;
  # * the original Cell order within a row is preserved;
  # * merged blocks may neither overlap each other nor cover another real Cell.
  #
  # The solver enumerates every legal layout. It either finds a unique layout,
  # several competing layouts (ambiguous coordinates) or no legal layout at
  # all (conflicting declarations).
  class GridLayout
    # A resolved merged block anchored at its top-left Cell.
    Anchor = Struct.new(:element_id, :row, :col, :across, :down, :label,
                        keyword_init: true) do
      def rect
        [row, col, row + down, col + across]
      end

      def cover?(row_number, column_number)
        row_number >= row && row_number <= row + down &&
          column_number >= col && column_number <= col + across
      end

      def anchor_ref
        GridLayout.coordinate(row, col)
      end

      def range_ref
        GridLayout.rect_ref(rect)
      end
    end

    # One complete, internally consistent assignment of columns.
    class Solution
      attr_reader :placements, :modes, :anchors

      def initialize
        @placements = {}        # element object_id => 1-based column
        @modes = {}             # element object_id => :fixed | :real | :placeholder
        @anchors = []
        @occupied = Hash.new { |hash, row| hash[row] = {} }  # row => col => id
        @coverage = Hash.new { |hash, row| hash[row] = [] }  # row => [from, to]
        @row_elements = Hash.new { |hash, row| hash[row] = [] }
      end

      def dup
        copy = super
        copy.instance_variable_set(:@placements, @placements.dup)
        copy.instance_variable_set(:@modes, @modes.dup)
        copy.instance_variable_set(:@anchors, @anchors.map(&:dup))
        copy.instance_variable_set(:@occupied, copy_hash(@occupied) { {} })
        copy.instance_variable_set(:@coverage, copy_hash(@coverage) { [] })
        copy.instance_variable_set(:@row_elements, copy_hash(@row_elements) { [] })
        copy
      end

      def column_of(element_id)
        @placements[element_id]
      end

      def placeholder?(element_id)
        @modes[element_id] == :placeholder
      end

      def occupied?(row_number, column_number)
        @occupied[row_number].key?(column_number)
      end

      def coverage_for(row_number)
        @coverage[row_number]
      end

      def elements_in_rows(row_from, row_to)
        (row_from..row_to).flat_map { |row| @row_elements[row] }
      end

      def place(element, column_number, mode)
        element_id = element[:id]
        row_number = element[:row]
        @placements[element_id] = column_number
        @modes[element_id] = mode
        @row_elements[row_number] << element_id
        return if mode == :placeholder

        @occupied[row_number][column_number] = element_id
        return if element[:across].zero? && element[:down].zero?

        register_anchor(element, column_number)
      end

      private

      def register_anchor(element, column_number)
        row_number = element[:row]
        anchor = Anchor.new(
          element_id: element[:id],
          row: row_number,
          col: column_number,
          across: element[:across],
          down: element[:down],
          label: element[:label]
        )
        @anchors << anchor
        (row_number..row_number + element[:down]).each do |covered_row|
          @coverage[covered_row] << [column_number,
                                     column_number + element[:across]]
        end
      end

      # Hash#dup drops the default block, so rebuild it explicitly.
      def copy_hash(hash, &default)
        copy = Hash.new { |h, k| h[k] = default.call }
        hash.each { |key, value| copy[key] = value.dup }
        copy
      end
    end

    Result = Struct.new(:status, :solutions, :errors, keyword_init: true)

    MAX_SOLUTIONS = 8
    MAX_ERRORS = 50

    def self.coordinate(row_number, column_number)
      "#{Roo::Utils.number_to_letter(column_number)}#{row_number}"
    end

    def self.rect_ref(rect)
      r1, c1, r2, c2 = rect
      "#{coordinate(r1, c1)}:#{coordinate(r2, c2)}"
    end

    # Intersection of two rectangles, expressed as an A1 range (or single
    # cell reference), or nil when they do not intersect.
    def self.intersection(rect_a, rect_b)
      r1 = [rect_a[0], rect_b[0]].max
      r2 = [rect_a[2], rect_b[2]].min
      c1 = [rect_a[1], rect_b[1]].max
      c2 = [rect_a[3], rect_b[3]].min
      return nil if r1 > r2 || c1 > c2

      rect_ref([r1, c1, r2, c2])
    end

    def self.resolve(elements)
      new(elements).resolve
    end

    def initialize(elements)
      @elements = elements
      @elements_by_id = elements.each_with_object({}) { |e, h| h[e[:id]] = e }
      @solutions = []
      @errors = []
    end

    def resolve
      if @elements.empty?
        return Result.new(status: :unique, solutions: [Solution.new], errors: [])
      end
      return resolve_simple if simple_table?

      grouped_rows = @elements.group_by { |element| element[:row] }.sort
      search(grouped_rows)
      aligned = align_to_explicit_anchors(@solutions)
      @solutions = aligned unless aligned.empty?
      build_result
    end

    # Without merges every coordinate is determined by the cell order and the
    # explicit indices; blank cells cannot be placeholders, so no backtracking
    # is needed.
    def simple_table?
      @elements.none? { |element| element[:across].nonzero? || element[:down].nonzero? }
    end

    def resolve_simple
      solution = Solution.new
      @elements.group_by { |element| element[:row] }.sort.each do |row_number, row_elements|
        cursor = 1
        row_elements.sort_by { |element| element[:ordinal] }.each do |element|
          column = element[:index] || cursor
          if element[:index] && element[:index] < cursor
            record_error("#{element[:label]}: explicit Index #{element[:index]} " \
                         "violates the cell order in row #{row_number}")
            return Result.new(status: :invalid, solutions: [], errors: @errors.uniq)
          end
          solution.place(element, column, element[:index] ? :fixed : :real)
          cursor = column + 1
        end
      end
      Result.new(status: :unique, solutions: [solution], errors: [])
    end

    def build_result
      status = if @solutions.empty?
                 :invalid
               elsif @solutions.one?
                 :unique
               else
                 :ambiguous
               end
      errors = status == :invalid ? @errors.uniq : []
      Result.new(status: status, solutions: @solutions, errors: errors)
    end

    # Iterative depth-first search: the tables may contain thousands of
    # cells, so a recursive walk would overflow the call stack.
    def search(grouped_rows)
      stack = [frame_for_row(grouped_rows, 0, Solution.new)]
      until stack.empty? || @solutions.size >= MAX_SOLUTIONS
        frame = stack.pop
        elements = frame[:elements]
        if frame[:index] == elements.size
          advance_row(stack, frame, grouped_rows)
          next
        end
        element = elements[frame[:index]]
        options = candidates(element, frame[:cursor], frame[:row], frame[:solution])
        push_options(stack, frame, element, options)
      end
    end

    def frame_for_row(grouped_rows, row_index, solution)
      row_number, row_elements = grouped_rows[row_index]
      ordered = row_elements.sort_by { |element| element[:ordinal] }
      {
        rows: grouped_rows,
        row_index: row_index,
        elements: ordered,
        index: 0,
        row: row_number,
        cursor: 1,
        solution: solution
      }
    end

    def advance_row(stack, frame, grouped_rows)
      next_index = frame[:row_index] + 1
      if next_index == grouped_rows.size
        @solutions << frame[:solution]
      else
        stack << frame_for_row(grouped_rows, next_index, frame[:solution])
      end
    end

    def push_options(stack, frame, element, options)
      options.reverse_each do |column_number, mode|
        branch_solution = branch(frame[:solution], options.size)
        next unless valid_placement?(element, column_number, mode,
                                    frame[:row], branch_solution)

        branch_solution.place(element, column_number, mode)
        stack << frame.merge(
          index: frame[:index] + 1,
          cursor: column_number + 1,
          solution: branch_solution
        )
      end
    end

    # A node with a single legal continuation cannot backtrack, so it may
    # mutate the solution in place; only genuine forks need copies.
    def branch(solution, option_count)
      option_count == 1 ? solution : solution.dup
    end

    # An explicit ss:Index is a fixed coordinate and therefore also anchors
    # the implicit column stream above it. The nearest preceding row carrying
    # implicit real cells must be able to place one of them in the explicit
    # column; every surviving layout must keep that cell in the column.
    def align_to_explicit_anchors(solutions)
      implicit_by_row = Hash.new { |hash, row| hash[row] = [] }
      @elements.each do |element|
        implicit_by_row[element[:row]] << element if element[:index].nil?
      end
      implicit_rows = implicit_by_row.keys.sort
      @elements.select { |element| element[:index] }.each do |anchor|
        target_row = implicit_rows.reverse.find { |row| row < anchor[:row] }
        next unless target_row

        above = implicit_by_row[target_row]
        matching = solutions.select do |solution|
          above.any? do |element|
            !solution.placeholder?(element[:id]) &&
              solution.column_of(element[:id]) == anchor[:index]
          end
        end
        solutions = matching unless matching.empty?
      end
      solutions
    end

    private

    # Possible [column, mode] pairs for one element, in document order.
    def candidates(element, cursor, row_number, solution)
      intervals = covered_intervals(solution, row_number)
      if element[:index]
        explicit = element[:index]
        if explicit < cursor
          record_error("#{element[:label]}: explicit Index #{explicit} violates " \
                       "the cell order in row #{row_number}")
          return []
        end
        return [[explicit, :fixed]]
      end

      options = []
      if element[:blank]
        placeholder_col = first_covered_column(cursor, intervals)
        options << [placeholder_col, :placeholder] if placeholder_col
      end
      options << [next_uncovered_column(cursor, intervals), :real]
      options
    end

    def valid_placement?(element, column_number, mode, row_number, solution)
      if mode != :placeholder
        anchor = covering_anchor(solution, row_number, column_number)
        if anchor
          record_error("#{element[:label]} at #{coord(row_number, column_number)} " \
                       "is covered by the merged block #{anchor.range_ref} " \
                       "declared by #{anchor.label}")
          return false
        end
        if solution.occupied?(row_number, column_number)
          record_error("#{element[:label]} at #{coord(row_number, column_number)} " \
                       "collides with another cell already placed in row #{row_number}")
          return false
        end
      end
      valid_merge?(element, column_number, row_number, solution)
    end

    def valid_merge?(element, column_number, row_number, solution)
      return true if element[:across].zero? && element[:down].zero?

      candidate_rect = [row_number, column_number,
                        row_number + element[:down],
                        column_number + element[:across]]
      solution.anchors.each do |anchor|
        next unless rectangles_overlap?(candidate_rect, anchor.rect)

        record_error("merged block #{self.class.rect_ref(candidate_rect)} of " \
                     "#{element[:label]} overlaps the merged block " \
                     "#{anchor.range_ref} declared by #{anchor.label}")
        return false
      end
      each_covered_real_cell(solution, candidate_rect) do |other, row, col|
        record_error("merged block #{self.class.rect_ref(candidate_rect)} of " \
                     "#{element[:label]} covers the existing cell " \
                     "#{coord(row, col)} (#{other[:label]})")
        return false
      end
      true
    end

    def record_error(message)
      @errors << message if @errors.size < MAX_ERRORS
    end

    def each_covered_real_cell(solution, rect)
      r1, c1, r2, c2 = rect
      solution.elements_in_rows(r1, r2).each do |element_id|
        next if solution.placeholder?(element_id)

        col = solution.column_of(element_id)
        next unless col >= c1 && col <= c2

        other = @elements_by_id[element_id]
        yield(other, other[:row], col)
      end
    end

    def covering_anchor(solution, row_number, column_number)
      solution.anchors.find { |anchor| anchor.cover?(row_number, column_number) }
    end

    def covered_intervals(solution, row_number)
      solution.coverage_for(row_number).sort
    end

    def first_covered_column(cursor, intervals)
      intervals.each do |from, to|
        next if to < cursor

        return [cursor, from].max if cursor <= to
      end
      nil
    end

    def next_uncovered_column(cursor, intervals)
      intervals.each do |from, to|
        return cursor if cursor < from

        cursor = to + 1 if cursor <= to
      end
      cursor
    end

    def rectangles_overlap?(rect_a, rect_b)
      r1, c1, r2, c2 = rect_a
      x1, y1, x2, y2 = rect_b
      r1 <= x2 && x1 <= r2 && c1 <= y2 && y1 <= c2
    end

    def coord(row_number, column_number)
      self.class.coordinate(row_number, column_number)
    end
  end
end
