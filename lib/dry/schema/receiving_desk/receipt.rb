# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # Immutable view of one published revision. A receipt always answers
      # from its own {Revision}, so paging and duplicate lookups keep returning
      # the line order, box codes, errors and duplicate membership that were
      # published at that revision, even after newer receipts exist.
      #
      # @api public
      class Receipt
        # @return [Integer]
        attr_reader :revision_number

        # @api private
        def initialize(revision, metrics)
          @revision = revision
          @metrics = metrics
          @revision_number = revision.number
          freeze
        end

        # @return [Integer] number of lines in this revision
        #
        # @api public
        def total_count
          @revision.total_count
        end

        # Expands one page of the whole packing list in published line order.
        # Only the requested rows are read from the order index.
        #
        # @param offset [Integer] zero-based row offset
        # @param limit [Integer] page size
        # @return [Page]
        #
        # @api public
        def page(offset: 0, limit: 20)
          rows = @revision.page(offset, limit).each_with_index.map do |(order, line), index|
            build_row(order, line, offset + index + 1, nil)
          end
          Page.new(rows: rows, total_count: total_count, offset: offset, limit: limit)
        end

        # @return [Integer] number of valid lines converted to +code+
        #
        # @api public
        def member_count(code)
          @revision.member_count(code)
        end

        # Expands one page of the duplicate members sharing one converted box
        # code, in the line order of this revision.
        #
        # @param code [Object] converted box code
        # @param offset [Integer] zero-based member offset
        # @param limit [Integer] page size
        # @return [CodePage]
        #
        # @api public
        def code_page(code, offset: 0, limit: 20)
          pairs = @revision.code_page(code, offset, limit)
          rows = pairs.each_with_index.map do |(order, line), index|
            build_row(order, line, @revision.position_of(order) + 1,
                      offset + index + 1)
          end
          CodePage.new(rows: rows, member_count: member_count(code), code: code,
                       offset: offset, limit: limit)
        end

        private

        # @api private
        def build_row(order, line, position, member_position)
          @metrics.record_row_read!
          Row.new(
            position: position,
            entry: line.entry,
            group: line.group,
            order: order,
            fields: line.fields,
            valid: line.valid?,
            errors: line.errors,
            converted_code: line.converted_code,
            duplicate: @revision.duplicate?(line),
            member_position: member_position
          )
        end
      end

      # One expanded line of a {Receipt} page.
      #
      # @api public
      class Row
        # @return [Integer] one-based line position in the revision
        attr_reader :position

        # @return [Object] fixed entry number
        attr_reader :entry

        # @return [String] supplier group
        attr_reader :group

        # @return [Object] sequence number
        attr_reader :order

        # @return [Hash] original line fields
        attr_reader :fields

        # @return [Hash] Dry::Schema error messages keyed by field
        attr_reader :errors

        # @return [Object, nil] converted box code when validation passed
        attr_reader :converted_code

        # @return [Integer, nil] one-based position within the queried code group
        attr_reader :member_position

        # @api private
        def initialize(position:, entry:, group:, order:, fields:, valid:, errors:,
                       converted_code:, duplicate:, member_position:)
          @position = position
          @entry = entry
          @group = group
          @order = order
          @fields = fields
          @valid = valid
          @errors = errors
          @converted_code = converted_code
          @duplicate = duplicate
          @member_position = member_position
          freeze
        end

        # @return [Boolean]
        #
        # @api public
        def valid?
          @valid
        end

        # @return [Boolean] true when another valid line shares the code
        #
        # @api public
        def duplicate?
          @duplicate
        end

        # @return [Boolean] true when the line can be put into storage
        #
        # @api public
        def storable?
          valid? && !duplicate?
        end
      end

      # A page of the whole packing list.
      #
      # @api public
      class Page
        # @return [Array<Row>]
        attr_reader :rows

        # @return [Integer]
        attr_reader :total_count

        # @return [Integer]
        attr_reader :offset

        # @return [Integer]
        attr_reader :limit

        # @api private
        def initialize(rows:, total_count:, offset:, limit:)
          @rows = rows
          @total_count = total_count
          @offset = offset
          @limit = limit
          freeze
        end
      end

      # A page of the members sharing one box code.
      #
      # @api public
      class CodePage
        # @return [Array<Row>]
        attr_reader :rows

        # @return [Object]
        attr_reader :code

        # @return [Integer]
        attr_reader :member_count

        # @return [Integer]
        attr_reader :offset

        # @return [Integer]
        attr_reader :limit

        # @api private
        def initialize(rows:, member_count:, code:, offset:, limit:)
          @rows = rows
          @member_count = member_count
          @code = code
          @offset = offset
          @limit = limit
          freeze
        end

        # @return [Integer]
        alias total_count member_count
      end
    end
  end
end
