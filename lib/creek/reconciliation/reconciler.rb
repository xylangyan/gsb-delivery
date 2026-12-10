# frozen_string_literal: true

module Creek
  module Reconciliation
    class Reconciler
      def initialize(job)
        @job = job.is_a?(Job) ? job : Job.new(job)
        @register = DispatchRegister.load(@job.register_path)
        @change_orders = @job.change_paths.map { |path| ChangeOrder.load(path) }
        @items = @change_orders.flat_map(&:items)
        @signoff_book =
          if @job.signoff_paths.any?
            SignoffBook.load(@job.signoff_paths)
          else
            SignoffBook.new
          end
        @books = {}
        @scan_index = {}
        @sheet_index = {}
        @scope_sheets = []
      end

      attr_reader :register, :items, :signoff_book, :books

      def run
        prepare_sources
        volume = Volume.new(@job)

        first_round = run_round(1, @job.first_label, @items, SignoffBook.new)
        volume.add_round(first_round)

        if @job.revision?
          revision_round = run_round(2, @job.revision_label, @items, @signoff_book)
          volume.add_round(revision_round)
          volume.mark_revision_diff!
        end

        volume
      ensure
        @books.each_value(&:close)
      end

      def scope_report(round_number: 1, findings: [], signoff: SignoffBook.new)
        build_scope(round_number, findings, signoff)
      end

      private

      def prepare_sources
        { jia: @job.jia_path, yi: @job.yi_path }.each do |role, path|
          book = SourceBook.new(role: role, path: path, label: role == :jia ? '甲册(1900)' : '乙册(1904)')
          @books[role] = book
          next unless book.available?

          wanted_orders = (@register.order_numbers(role) + @items.map(&:order_no)).uniq
          register_entries = @register.entries_for_role(role)
          permanent_ids = register_entries.map(&:permanent_id).uniq

          permanent_ids.each do |permanent_id|
            entries = register_entries.select { |entry| entry.permanent_id == permanent_id }
            registered_name = entries.map(&:sheet_name).find { |name| !name.empty? }
            sheet = book.sheet_for_permanent_id(permanent_id, registered_name: registered_name)

            if sheet.nil?
              record_scope_sheet(role, permanent_id, entries, nil, :missing_from_workbook, nil)
              next
            end

            @sheet_index[[role, permanent_id]] = sheet
            unless book.part_accessible?(sheet)
              record_scope_sheet(role, permanent_id, entries, sheet, :inaccessible_part, nil)
              next
            end

            scan = book.scan(sheet, wanted_orders, permanent_id: permanent_id)
            @scan_index[[role, permanent_id]] = scan
            record_scope_sheet(role, permanent_id, entries, sheet, :scanned, scan)
          end
        end
      end

      def record_scope_sheet(role, permanent_id, entries, sheet, state, scan)
      order_numbers = entries.map(&:order_no).uniq
        @scope_sheets << {
          role: role,
          permanent_id: permanent_id,
          registered_name: entries.map(&:sheet_name).find { |name| !name.empty? },
          register_order_numbers: order_numbers,
          state: state,
          sheet_name: sheet&.name,
          sheet_id: sheet&.sheetid,
          rid: sheet&.rid,
          part: sheet&.sheetfile,
          accessible: state == :scanned,
          error: scan&.error,
          stats: scan&.stats || empty_stats,
          order_rows_indexed: scan&.order_index&.values&.map(&:size)&.sum || 0
        }
      end

      def run_round(number, label, items, signoff)
        revoked = signoff.revoked_permanent_ids.to_set
        findings = items.map { |item| evaluate_item(item, signoff, revoked, number) }
        apply_supplement_actions!(findings, signoff) if number > 1
        scope = build_scope(number, findings, signoff)
        RoundResult.new(
          number: number,
          label: label,
          findings: findings,
          scope: scope,
          signoff_records: signoff.records
        )
      end

      # Sign-off readable cells are supplementary evidence attached to the exact
      # resolved worksheet/cell they corroborate. They only annotate the records
      # they genuinely touch.
      def apply_supplement_actions!(findings, signoff)
        signoff.evidence_cells.each do |record|
          findings.each do |finding|
            next unless finding.item.order_no == record.order_no && record.cell

            matched = finding.yi_evidences.any? do |evidence|
              evidence.permanent_id.to_s == record.permanent_id.to_s && evidence.cell == record.cell
            end
            next unless matched

            finding.revision_actions << {
              type: :supplement_cell,
              signoff_id: record.signoff_id,
              permanent_id: record.permanent_id,
              cell: record.cell,
              value: record.value,
              detail: "签收补证可读格 #{record.permanent_id}!#{record.cell}=#{record.value}" \
                      "（#{record.signoff_id}），与档案扫描证据核对一致"
            }
          end
        end
      end

      def evaluate_item(item, signoff, revoked, round_number)
        jia_set = locate(:jia, item, revoked, signoff)
        yi_set = locate(:yi, item, revoked, signoff)
        Evaluator.new.evaluate(item, jia_set, yi_set, round_number)
      end

      def locate(role, item, revoked, signoff)
        locations = []
        candidate_pids = register.entries_for_order(item.order_no)
                                   .select { |entry| entry.book_scope.nil? || entry.book_scope == role }
                                   .map(&:permanent_id).uniq

        candidate_pids.each do |permanent_id|
          locations.concat(locate_pid(role, item, permanent_id, revoked, signoff))
        end

        if locations.empty?
          locations.concat(content_fallback(role, item, revoked, signoff))
        end

        if locations.empty?
          return LocationSet.new(
            role: role,
            state: @books[role]&.available? ? :no_candidate : :book_unavailable,
            locations: [marker_location(role, item, :not_registered, false, signoff)]
          )
        end

        state =
          if locations.all? { |location| location.evidence&.value_kind == :inaccessible }
            :inaccessible
          else
            :located
          end
        LocationSet.new(role: role, state: state, locations: locations)
      end

      def locate_pid(role, item, permanent_id, revoked, signoff)
        scan = @scan_index[[role, permanent_id]]
        sheet = @sheet_index[[role, permanent_id]]
        is_revoked = revoked.include?(permanent_id)
        signoff_id = signoff.records.find { |record| record.action == :revoke && record.permanent_id == permanent_id }&.signoff_id

        if scan.nil?
          return [inaccessible_location(role, item, permanent_id, sheet, is_revoked, signoff_id)]
        end

        bundles = scan.matched_rows[item.order_no] || []
        return [] if bundles.empty?

        bundles.flat_map do |bundle|
          row_number = bundle[:row]
          evidence = field_evidence(scan, item, bundle, role, permanent_id, row_number)
          origin = { source: :register, signoff_id: signoff_id }
          [Location.new(evidence: evidence, revoked: is_revoked, origin: origin)]
        end
      end

      def field_evidence(scan, item, bundle, role, permanent_id, row_number)
        cells = bundle[:cells]
        column = scan.field_column(item.field_key)

        evidence = column ? cells[column] : nil
        if evidence.nil? && item.public_send(role == :jia ? :jia_cell : :yi_cell)
          claimed = item.public_send(role == :jia ? :jia_cell : :yi_cell)
          evidence = cells.values.find { |cell| CellRef.normalize(cell.cell) == claimed }
          column, = CellRef.split(claimed) if column.nil? && claimed
        end

        return evidence if evidence

        if column.nil?
          claimed = item.public_send(role == :jia ? :jia_cell : :yi_cell)
          column, = CellRef.split(claimed) if claimed
        end
        return nil unless column

        marker = item.field_key.to_s == 'format_trace' ? CellEvidence.absent(identity_position(role, permanent_id, scan.sheet, "#{column}#{row_number}", row_number, column)) : CellEvidence.missing(identity_position(role, permanent_id, scan.sheet, "#{column}#{row_number}", row_number, column))
        marker
      end

      def content_fallback(role, item, revoked, signoff)
        results = []
        @scan_index.each do |(book_role, permanent_id), scan|
          next unless book_role == role
          next unless scan.order_row_numbers(item.order_no).any?

          bundles = scan.matched_rows[item.order_no] || []
          bundles.each do |bundle|
            evidence = field_evidence(scan, item, bundle, role, permanent_id, bundle[:row])
            is_revoked = revoked.include?(permanent_id)
            results << Location.new(
              evidence: evidence,
              revoked: is_revoked,
              origin: { source: :content_fallback }
            )
          end
        end
        results
      end

      def inaccessible_location(role, item, permanent_id, sheet, revoked, signoff_id)
        claimed = item.public_send(role == :jia ? :jia_cell : :yi_cell)
        column, row = CellRef.split(claimed)
        position = identity_position(role, permanent_id, sheet, claimed, row, column)
        evidence = CellEvidence.inaccessible(position)
        Location.new(evidence: evidence, revoked: revoked, origin: { source: :register, signoff_id: signoff_id })
      end

      def marker_location(role, item, kind, revoked, signoff)
        claimed = item.public_send(role == :jia ? :jia_cell : :yi_cell)
        column, row = CellRef.split(claimed)
        book = @books[role]
        position = {
          role: role,
          source_path: book&.path,
          date_system: book&.date_system,
          permanent_id: nil,
          sheet_name: nil,
          rid: nil,
          sheet_part: nil,
          cell: claimed,
          row: row,
          column: column
        }
        evidence =
          if kind == :inaccessible
            CellEvidence.inaccessible(position)
          else
            CellEvidence.not_registered(position)
          end
        Location.new(evidence: evidence, revoked: revoked, origin: { source: :none })
      end

      def identity_position(role, permanent_id, sheet, cell, row, column)
        book = @books[role]
        {
          role: role,
          source_path: book&.path,
          date_system: book&.date_system,
          permanent_id: permanent_id,
          sheet_name: sheet&.name,
          rid: sheet&.rid,
          sheet_part: sheet&.sheetfile,
          cell: cell,
          row: row,
          column: column
        }
      end

      def build_scope(number, findings, signoff)
        status_counts = findings.group_by(&:status).transform_values(&:size)
        unconfirmed = findings.select { |finding| unconfirmed_status?(finding.status) }.flat_map do |finding|
          positions_for_unconfirmed(finding)
        end

        duplicate_groups = findings.select(&:duplicate_order).map do |finding|
          {
            record_id: finding.record_id,
            order_no: finding.item.order_no,
            field: finding.item.field,
            status: finding.status,
            locations: finding.yi_locations.map do |location|
              evidence = location.evidence
              {
                role: :yi,
                permanent_id: evidence&.permanent_id,
                sheet_name: evidence&.sheet_name,
                cell: evidence&.cell,
                value: evidence&.display_value,
                type: evidence&.semantic_label,
                revoked: location.revoked
              }
            end
          }
        end

        {
          round: number,
          label: number == 1 ? @job.first_label : @job.revision_label,
          generated_at: Time.now.iso8601,
          books: @books.values.map(&:to_h),
          register: {
            path: @job.register_path,
            entry_count: @register.entries.size,
            uniqueness_violations: @register.uniqueness_violations
          },
          signoffs: {
            path: @job.signoff_paths,
            records: signoff.records.map(&:to_h),
            revoked_permanent_ids: signoff.revoked_permanent_ids,
            retain_directives: signoff.retain_directives.map(&:to_h),
            evidence_cells: signoff.evidence_cells.map(&:to_h)
          },
          registered_sheets: @scope_sheets.map { |sheet| sheet.merge(round: number) },
          unregistered_physical_sheets: unregistered_physical_sheets,
          totals: {
            change_items: @items.size,
            registered_sheets: @scope_sheets.size,
            accessible_sheets: @scope_sheets.count { |sheet| sheet[:accessible] },
            inaccessible_sheets: @scope_sheets.count { |sheet| sheet[:state] != :scanned },
            cells_scanned: @scope_sheets.sum { |sheet| sheet[:stats][:cell_elements] || 0 },
            style_only_cells: @scope_sheets.sum { |sheet| sheet[:stats][:style_only_cells] || 0 },
            findings: findings.size
          },
          findings_by_status: status_counts,
          unconfirmed_positions: unconfirmed,
          duplicate_groups: duplicate_groups
        }
      end

      def unregistered_physical_sheets
        @books.flat_map do |role, book|
          next [] unless book.available?

          registered = @scope_sheets.select { |sheet| sheet[:role] == role }.map { |sheet| sheet[:sheet_id].to_s }
          book.physical_sheets.reject { |sheet| registered.include?(sheet.sheetid.to_s) }.map do |sheet|
            {
              role: role,
              sheet_id: sheet.sheetid,
              name: sheet.name,
              rid: sheet.rid,
              part: sheet.sheetfile
            }
          end
        end
      end

      def positions_for_unconfirmed(finding)
        locations = []
        if finding.status == :hold_duplicate
          finding.yi_locations.each do |location|
            locations << unconfirmed_entry(finding, location, :yi) if location.evidence
          end
          return locations
        end

        if finding.jia_evidence && unconfirmed_kind?(finding.jia_evidence) && finding.jia_evidence.value_kind != :not_registered
          locations << unconfirmed_entry(finding, finding.jia_location, :jia)
        end
        finding.yi_locations.each do |location|
          next unless location.evidence && unconfirmed_kind?(location.evidence)

          locations << unconfirmed_entry(finding, location, :yi)
        end
        locations
      end

      def unconfirmed_entry(finding, location, role)
        evidence = location.evidence
        {
          record_id: finding.record_id,
          order_no: finding.item.order_no,
          field: finding.item.field,
          status: finding.status,
          role: role,
          permanent_id: evidence.permanent_id,
          sheet_name: evidence.sheet_name,
          cell: evidence.cell,
          reason: finding.summary,
          value: evidence.display_value
        }
      end

      def unconfirmed_status?(status)
        %w[missing_incoming pending_inaccessible hold_duplicate unattributed type_mismatch].include?(status.to_s)
      end

      def unconfirmed_kind?(evidence)
        %i[missing inaccessible not_registered].include?(evidence.value_kind) ||
          (evidence.value_kind == :empty && false)
      end

      def empty_stats
        { cell_elements: 0, valued_cells: 0, style_only_cells: 0, rows_seen: 0 }
      end
    end
  end
end
