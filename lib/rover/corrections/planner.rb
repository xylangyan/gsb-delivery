module Rover
  module Corrections
    # Chooses the cheapest set of original-cell edits that satisfies every
    # explicit correction while preserving all signatures, or explains
    # why no such set exists.
    #
    # Search works over distinct original cells, not view cells, because
    # one original table can appear on either side of several views and
    # remains a single table. Candidate lists stay small; combinations
    # are pruned before any coverage work, and every coverage test is an
    # interval-block subtraction, so a repeated key is never expanded.
    class Planner
      Result = Struct.new(:edits, :dispositions, :verification, keyword_init: true) do
        def applied?
          true
        end

        def total_cost
          edits.sum { |e| e.cost || 0 }
        end

        def to_h
          {
            applied: true,
            total_cost: total_cost,
            edits: edits.map(&:to_h),
            requests: dispositions.map(&:to_h),
            verification: verification.map(&:to_h)
          }
        end
      end

      Failure = Struct.new(:reason, :blockers, :alternatives, keyword_init: true) do
        def applied?
          false
        end

        def to_h
          {
            applied: false,
            reason: reason,
            blockers: blockers.map { |b| b.respond_to?(:to_h) ? b.to_h : b },
            alternatives: alternatives.map { |a| a.respond_to?(:to_h) ? a.to_h : a }
          }
        end
      end

      Candidate = Struct.new(:request, :source, :row, :column, :edit, keyword_init: true) do
        def key
          [source, row, column]
        end
      end

      RequestRead = Struct.new(:request, :before, :after, keyword_init: true) do
        def to_h
          {request: request.to_h, before: before.to_h, after: after.to_h}
        end
      end

      attr_reader :views, :sources, :requests, :signatures, :allowances

      def initialize(views:, sources:, requests:, signatures: [], allowances: [])
        @views = views
        @sources = sources
        @requests = requests.map { |r| normalize_request(r) }
        @signatures = signatures
        @allowances = allowances.map { |a| normalize_allowance(a) }
        @views_by_name = views.to_h { |v| [v.name, v] }
        @sources_by_name = sources.to_h { |s| [s.name, s] }
        @initial = State.new(sources)
        index_signatures
      end

      def solve
        candidates = @requests.map { |request| [request, candidates_for(request)] }
        empty = candidates.select { |_, cs| cs.empty? }
        unless empty.empty?
          return Failure.new(
            reason: "no admissible original cell for an explicit correction",
            blockers: empty.flat_map { |request, _| blockers_for(request) },
            alternatives: empty.flat_map { |request, _| alternatives_for(request) }
          )
        end

        best = search(candidates)
        return no_joint_solution(candidates, @nearest_failure&.dig(:violations)) if best.nil?

        verification = verify(best[:edits])
        return no_joint_solution(candidates, verification) unless verification.empty?

        Result.new(
          edits: best[:edits],
          dispositions: read_requests(best[:edits]),
          verification: verification
        )
      end

      def candidates_for(request)
        view = @views_by_name.fetch(request.view)
        candidates = []
        cells_for(request, view).each do |source_name, row|
          candidate = build_candidate(request, source_name, row)
          candidates << candidate if candidate
        end
        contributors = contributor_cells(request, view)
        candidates.sort_by do |c|
          [c.edit.cost || 0, contributors.include?(c.key) ? 0 : 1, c.source, c.row]
        end
      end

      def blockers_for(request)
        view = @views_by_name.fetch(request.view)
        cells_for(request, view).filter_map do |source_name, row|
          candidate_blocker(request, source_name, row)
        end
      end

      # Re-read one request through the same join after the plan.
      def read_request(request, edits)
        view = @views_by_name.fetch(request.view)
        state = State.new(@sources, edits)
        before = view.read(request.left_row, request.right_row, request.column)
        after = view.read(request.left_row, request.right_row, request.column, state: state)
        RequestRead.new(request: request, before: before, after: after)
      end

      def verify(edits)
        Verifier.new(
          views: @views, sources: @sources, requests: @requests, signatures: @signatures
        ).verify(edits)
      end

      private

      def normalize_request(request)
        request.column = request.column.to_s
        request.origins = request.origins&.map do |o|
          o.is_a?(OriginalCell) ? o : OriginalCell.new(source: o[:source].to_s, row: o[:row], column: request.column)
        end
        request
      end

      def normalize_allowance(allowance)
        allowance.source = allowance.source.to_s
        allowance.column = allowance.column.to_s
        allowance.rows = IntervalSet.from(allowance.rows)
        allowance
      end

      def index_signatures
        @signed_cell = Hash.new { |h, k| h[k] = [] }
        @signed_origin = Hash.new { |h, k| h[k] = [] }
        @signatures.each do |sig|
          case sig
          when SignedCell
            unless sig.scope.is_a?(Block)
              sig.scope = Block.from(left: sig.scope[:left], right: sig.scope[:right])
            end
            sig.origin_rows = IntervalSet.from(sig.origin_rows) if sig.origin_rows && !sig.origin_rows.is_a?(IntervalSet)
            @signed_cell[[sig.view.to_s, sig.column.to_s]] << sig
            if sig.origin_source
              @signed_origin[[sig.origin_source.to_s, sig.column.to_s]] << sig
            end
          when SignedOrigin
            sig.rows = IntervalSet.from(sig.rows)
            @signed_origin[[sig.source.to_s, sig.column.to_s]] << sig
          else
            raise ArgumentError, "Unknown signature: #{sig.inspect}"
          end
        end
      end

      def build_candidate(request, source_name, row)
        source = @sources_by_name[source_name]
        return nil unless source && source.include?(request.column)

        blocker = candidate_blocker(request, source_name, row)
        return nil if blocker

        allowance = allowance_for(source_name, request.column, row)
        Edit.new(
          source: source_name,
          row: row,
          column: request.column,
          old_value: source.value(row, request.column),
          new_value: request.value,
          cost: allowance&.cost
        )
        Candidate.new(request: request, source: source_name, row: row,
                      column: request.column,
                      edit: Edit.new(
                        source: source_name, row: row, column: request.column,
                        old_value: source.value(row, request.column),
                        new_value: request.value, cost: allowance&.cost
                      ))
      end

      def candidate_blocker(request, source_name, row)
        source = @sources_by_name[source_name]
        return Blocker.new(kind: :missing_source, request: request, source: source_name, row: row,
                           column: request.column, detail: "unknown original table") unless source
        unless source.include?(request.column)
          return Blocker.new(kind: :missing_column, request: request, source: source_name, row: row,
                             column: request.column, detail: "original table lacks the business column")
        end

        allowance = allowance_for(source_name, request.column, row)
        unless allowance
          return Blocker.new(kind: :not_permitted, request: request, source: source_name, row: row,
                             column: request.column, detail: "no allowance covers this original cell")
        end
        unless allowance.value.nil? || allowance.value == request.value
          return Blocker.new(kind: :wrong_value, request: request, source: source_name, row: row,
                             column: request.column, detail: "allowance permits #{allowance.value.inspect}, not #{request.value.inspect}")
        end
        if signed_origin?(source_name, row, request.column)
          return Blocker.new(kind: :signed_origin, request: request, source: source_name, row: row,
                             column: request.column, detail: "signed original cell cannot change")
        end
        if join_key?(request.view, source_name, request.column)
          return Blocker.new(kind: :join_key, request: request, source: source_name, row: row,
                             column: request.column, detail: "join key cannot change")
        end
        nil
      end

      Blocker = Struct.new(:kind, :request, :source, :row, :column, :detail, keyword_init: true) do
        def to_h
          {kind: kind, request: request.label, source: source, row: row,
           column: column, detail: detail}
        end
      end

      def allowance_for(source, column, row)
        @allowances.find do |a|
          a.source == source.to_s && a.column == column.to_s && a.covers?(row)
        end
      end

      def signed_origin?(source, row, column)
        @signed_origin[[source.to_s, column.to_s]].any? do |sig|
          if sig.is_a?(SignedOrigin)
            sig.rows.include?(row)
          else
            sig.origin_locked? && sig.origin_source.to_s == source.to_s &&
              sig.origin_rows.include?(row)
          end
        end
      end

      def join_key?(view_name, source_name, column)
        view = @views_by_name[view_name]
        source = @sources_by_name[source_name]
        view.key_columns_for(source).include?(column.to_s)
      end

      # Original cells that currently supply the addressed request cell.
      def contributor_cells(request, view)
        cells = []
        view.left.include?(request.column) && (cells << [view.left.name, request.left_row])
        if request.right_row
          cell = view.read(request.left_row, request.right_row, request.column)
          cells << [cell.source.to_s, cell.source_row] if cell.origin
        end
        cells.select do |source, row|
          table = @sources_by_name[source]
          table && table.include?(request.column) && table.value(row, request.column) != request.value
        end
      end

      # Candidate origin cells. A delivered cell is a function of exactly
      # the two paired original rows, so at most those two cells can
      # change it. A repeated key never broadens the candidate list,
      # however many rows share the key.
      #
      # An explicit `origins` list is exhaustive and is intersected with
      # the pair: an origin outside the pair could never supply this cell.
      def cells_for(request, view)
        pair = []
        pair << [view.left.name, request.left_row] if view.left.include?(request.column)
        if request.right_row && view.right.include?(request.column)
          pair << [view.right.name, request.right_row]
        end
        if request.origins && !request.origins.empty?
          allowed = request.origins.map { |o| [o.source.to_s, o.row] }
          return pair.select { |cell| allowed.include?(cell) }
        end
        pair
      end

      def search(candidates)
        best = nil
        nearest = nil
        budget = 100_000
        nodes = [{index: 0, chosen: {}}]
        until nodes.empty?
          node = nodes.pop
          if node[:index] == candidates.size
            cost = node[:chosen].values.sum { |e| e.cost || 0 }
            edits = node[:chosen].values
            # Only a complete combination is verified; pruned prefixes
            # never reach this point.
            violations = verify(edits)
            if violations.empty?
              next if best && cost >= best[:cost]

              best = {cost: cost, edits: edits}
            elsif nearest.nil? || cost <= nearest[:cost]
              nearest = {cost: cost, edits: edits, violations: violations}
            end
            next
          end

          request, choices = candidates[node[:index]]
          choices.each do |candidate|
            chosen = node[:chosen]
            key = candidate.key
            if chosen.key?(key)
              next unless chosen[key].new_value == candidate.edit.new_value
            else
              chosen = chosen.merge(key => candidate.edit)
            end
            partial = chosen.values.sum { |e| e.cost || 0 }
            next if best && partial >= best[:cost]

            budget -= 1
            return best if budget <= 0

            nodes << {index: node[:index] + 1, chosen: chosen}
          end
        end
        @nearest_failure = nearest
        best
      end

      def read_requests(edits)
        @requests.map { |request| read_request(request, edits) }
      end

      def alternatives_for(request)
        view = @views_by_name.fetch(request.view)
        cells_for(request, view).map do |source_name, row|
          {
            source: source_name,
            row: row,
            blocker: candidate_blocker(request, source_name, row)&.to_h
          }
        end
      end

      def no_joint_solution(candidates, verification = nil)
        blockers = []
        alternatives = []
        # First: signatures that directly pin the addressed cells or the
        # candidate original cells. These are the true joint blockers.
        candidates.each do |request, choices|
          alternatives << {
            request: request.label,
            candidates: choices.map { |c| c.edit.to_h }
          }
          view = @views_by_name.fetch(request.view)
          @signed_cell[[view.name, request.column]].each do |sig|
            next unless sig.scope.cover?(request.left_row, request.right_row)
            next unless sig.origin_value_conflict?(request.value)

            blockers << Conflict.new(
              kind: :signed_view_cell,
              subject: request.label,
              detail: "this view cell is signed to origin #{sig.origin_source} rows #{sig.origin_rows} "                       "and value #{sig.value.inspect}"
            )
          end
          choices.each do |candidate|
            @signed_origin[[candidate.source, candidate.column]].each do |sig|
              blocker = signed_origin_conflict(sig, candidate)
              blockers << blocker if blocker
            end
          end
          # Candidates excluded before search still explain the deadlock
          # (a signed original cell, a fixed join key, or no allowance).
          blockers_for(request).each do |blocker|
            blockers << Conflict.new(kind: blocker.kind, subject: blocker.request.label,
                                     detail: "#{blocker.source}[#{blocker.row}]: #{blocker.detail}")
          end
        end
        if verification
          verification.each do |violation|
            blockers << Conflict.new(kind: violation.kind, subject: violation.subject, detail: violation.detail)
          end
        end
        if blockers.empty?
          blockers << Conflict.new(kind: :no_common_edit, subject: "all views", detail: "no candidate set applies to every signed view")
        end
        Failure.new(
          reason: blockers.empty? ? "no edit set meets every signed value and correction at once" : "signed views conflict with the explicit correction",
          blockers: blockers.uniq(&:to_h),
          alternatives: alternatives
        )
      end

      def signed_origin_conflict(sig, candidate)
        rows =
          if sig.is_a?(SignedOrigin)
            sig.rows
          else
            sig.origin_rows
          end
        return nil unless rows&.include?(candidate.row)

        Conflict.new(
          kind: :signed_origin_cell,
          subject: "#{candidate.source}[#{candidate.row}].#{candidate.column}",
          detail: "this original cell is signed as another view's contributor"
        )
      end

      Conflict = Struct.new(:kind, :subject, :detail, keyword_init: true) do
        def to_h
          {kind: kind, subject: subject, detail: detail}
        end
      end
    end
  end
end
