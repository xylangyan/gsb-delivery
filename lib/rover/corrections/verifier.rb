module Rover
  module Corrections
    # One delivered view cell after a planned edit set, with the original
    # cell that supplied it.
    Change = Struct.new(:before, :after, keyword_init: true) do
      def changed?
        before.value != after.value || before.source != after.source ||
          before.source_row != after.source_row
      end

      def to_h
        {before: before.to_h, after: after.to_h}
      end
    end

    # Verifies a whole solution: every request is met, every signed value
    # and origin holds, and a changed view cell is explicitly requested.
    # Everything works on interval blocks over original row numbers.
    class Verifier
      attr_reader :views, :sources, :requests, :signatures

      def initialize(views:, sources:, requests:, signatures: [])
        @views = views
        @sources = sources
        @requests = requests
        @signatures = signatures
        @views_by_name = views.to_h { |v| [v.name, v] }
        @cells = sources.to_h { |s| [s.name, {}] }
      end

      def verify(edits)
        errors = []
        state = State.new(@sources, edits)

        @requests.each do |request|
          cell = @views_by_name.fetch(request.view).read(
            request.left_row, request.right_row, request.column, state: state
          )
          unless cell.value == request.value
            errors << Violation.new(kind: :request_value, subject: request.label,
                                    detail: "expected #{request.value.inspect}, got #{cell.value.inspect}")
          end
          if request.origins && !request.origins.empty?
            allowed = request.origins.map { |o| [o.source.to_s, o.row, o.column.to_s] }
            actual = [cell.source&.to_s, cell.source_row, cell.column.to_s]
            unless allowed.include?(actual)
              errors << Violation.new(kind: :request_origin, subject: request.label,
                                      detail: "delivered origin #{actual.inspect} is outside #{allowed.inspect}")
            end
          end
        end

        @signatures.each do |sig|
          case sig
          when SignedOrigin
            errors.concat(verify_signed_origin(sig, edits))
          when SignedCell
            errors.concat(verify_signed_cell(sig, state))
          end
        end

        errors.concat(verify_no_unrequested_changes(edits))
        errors
      end

      private

      Violation = Struct.new(:kind, :subject, :detail, keyword_init: true) do
        def to_h
          {kind: kind, subject: subject, detail: detail}
        end
      end

      def verify_signed_origin(sig, edits)
        violations = []
        edits.each do |edit|
          next unless edit.source.to_s == sig.source.to_s && edit.column.to_s == sig.column.to_s
          next unless sig.rows.include?(edit.row)

          violations << Violation.new(kind: :signed_origin, subject: "#{edit.source}[#{edit.row}].#{edit.column}",
                                      detail: "signed original cell is edited")
        end
        violations
      end

      def verify_signed_cell(sig, state)
        view = @views_by_name.fetch(sig.view)
        column = sig.column.to_s
        violations = []
        scope = sig.scope
        if sig.origin_source && sig.origin_rows
          origin_block = view.origin_blocks(sig.origin_source, sig.origin_rows, column, state: state)
          unless scope.covered_by?([origin_block])
            violations << Violation.new(
              kind: :signed_origin_coverage, subject: sig.view,
              detail: "signed scope is not fully supplied by #{sig.origin_source} rows #{sig.origin_rows}"
            )
          end
          # A signed origin is also locked, even if the value is unchanged.
          state.edits.each do |_key, edit|
            next unless edit.source.to_s == sig.origin_source.to_s && edit.column.to_s == column
            next unless sig.origin_rows.include?(edit.row)

            violations << Violation.new(
              kind: :signed_origin_edit, subject: "#{edit.source}[#{edit.row}].#{column}",
              detail: "signed origin cell may not be edited"
            )
          end
        end

        value_block = view.delivery_blocks(column, state: state)[sig.value]
        unless scope.covered_by?([value_block || Block.empty])
          violations << Violation.new(
            kind: :signed_value, subject: sig.view,
            detail: "signed scope no longer delivers #{sig.value.inspect}"
          )
        end
        violations
      end

      # A changed value may only appear inside a correction's explicit
      # scope. With a registered origin, the change is also authorized on
      # every pair that origin supplies: the origin itself was named, so
      # its other deliveries are covered too. A request without an origin
      # covers exactly its one addressed cell.
      def verify_no_unrequested_changes(edits)
        violations = []
        state = State.new(@sources, edits)
        initial = State.new(@sources)
        @views.each do |view|
          column_edits = edits.select { |e| view.business_columns.include?(e.column.to_s) && (view.left.name == e.source.to_s || view.right.name == e.source.to_s) }
          next if column_edits.empty?

          column_edits.group_by { |e| e.column.to_s }.each do |column, cell_edits|
            affected = view.affected_block(column, initial: initial, final: state)
            next if affected.empty?

            authorizations = authorizations_for(view, column, state)
            next if affected.covered_by?(authorizations)

            cell_edits.each do |edit|
              violations << Violation.new(
                kind: :unrequested_change, subject: view.name,
                detail: "edit #{edit.source}[#{edit.row}].#{edit.column} changes a cell with no explicit correction"
              )
            end
          end
        end
        violations
      end

      def authorizations_for(view, column, state = nil)
        blocks = []
        @requests.each do |request|
          next unless request.view.to_s == view.name && request.column.to_s == column.to_s

          scope =
            if request.origins && !request.origins.empty?
              request.origins.flat_map do |origin|
                view.origin_blocks(origin.source.to_s, IntervalSet.single(origin.row), column, state: state).rects
              end
            else
              [AtomicRect.new(
                left_from: request.left_row, left_to: request.left_row + 1,
                right_from: request.right_row || -1,
                right_to: request.right_row ? request.right_row + 1 : 0
              )]
            end
          blocks.concat(Array(scope))
        end
        blocks
      end
    end
  end
end
