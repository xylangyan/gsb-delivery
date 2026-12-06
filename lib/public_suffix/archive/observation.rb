# frozen_string_literal: true

# = Public Suffix
#
# Domain name parser based on the Public Suffix List.
#
# Copyright (c) 2009-2026 Simone Carletti <weppos@weppos.net>

module PublicSuffix
  module Archive

    # A single saved count of one host.
    #
    # +id+ is the original number of the archival record. +from+ and +to+
    # describe the inclusive window in which the observation may have occurred.
    # +date+ pins the occurrence to one day. +batch+ groups records that a
    # receipt can refer to as a whole. +version+ pins the observation to one
    # complete rule version.
    class Observation

      attr_reader :id, :host, :count, :from, :to, :batch, :date, :index, :version

      def initialize(id:, host:, count:, from: nil, to: nil, batch: nil, date: nil, index: nil, version: nil)
        @id      = id.to_s
        @host    = host.to_s
        @count   = Integer(count || 0)
        raise Error, "negative count for observation `#{@id}`" if @count.negative?

        @from    = Archive.parse_date(from)
        @to      = Archive.parse_date(to)
        @batch   = batch && batch.to_s
        @date    = Archive.parse_date(date)
        @index   = index
        @version = version && version.to_s

        if @from && @to && @from > @to
          raise Error, "observation `#{@id}` ends before it starts"
        end
        if @date && @from && @date < @from
          raise Error, "observation `#{@id}` occurs before its window"
        end
        if @date && @to && @date > @to
          raise Error, "observation `#{@id}` occurs after its window"
        end
      end

      def window_from
        date || from
      end

      def window_to
        date || to
      end

      def to_h
        {
          "id"      => id,
          "host"    => host,
          "count"   => count,
          "from"    => Archive.format_date(from),
          "to"      => Archive.format_date(to),
          "batch"   => batch,
          "date"    => Archive.format_date(date),
          "version" => version,
        }
      end

    end

    # A crossing receipt that ties observations together.
    #
    # A +same_date+ receipt asserts that all of its members describe the same
    # occurrence day and therefore must be interpreted with one complete rule
    # version. A +before+ receipt asserts that the +earlier+ operand happened
    # before the +later+ operand.
    class Receipt

      SAME_KINDS   = [:same_date, :same_version, :same, :date, "same_date", "same_version", "same", "date"].freeze
      BEFORE_KINDS = [:before, :earlier, :order, "before", "earlier", "order"].freeze

      attr_reader :id, :kind, :members, :earlier, :later, :date, :index

      def initialize(id:, kind: :same_date, members: nil, earlier: nil, later: nil, date: nil, index: nil)
        @id    = id.to_s
        @kind  = normalize_kind(kind)
        @date  = Archive.parse_date(date)
        @index = index

        if same?
          @members = Array(members).map(&:to_s)
          raise Error, "receipt `#{@id}` has no members" if @members.empty?
        else
          @earlier = earlier
          @later   = later
          raise Error, "receipt `#{@id}` needs an earlier and a later operand" if earlier.nil? || later.nil?
        end
      end

      def same?
        SAME_KINDS.include?(kind)
      end

      def before?
        BEFORE_KINDS.include?(kind)
      end

      def kind_name
        same? ? "same_date" : "before"
      end

      def to_h
        if same?
          {
            "id"      => id,
            "kind"    => kind_name,
            "members" => members,
            "date"    => Archive.format_date(date),
          }
        else
          {
            "id"      => id,
            "kind"    => kind_name,
            "earlier" => serialize_operand(earlier),
            "later"   => serialize_operand(later),
            "date"    => Archive.format_date(date),
          }
        end
      end

      private

      def normalize_kind(kind)
        return :same_date if SAME_KINDS.include?(kind)

        return :before if BEFORE_KINDS.include?(kind)

        raise Error, "unsupported receipt kind `#{kind}`"
      end

      def serialize_operand(operand)
        operand.is_a?(Array) ? operand.map(&:to_s) : operand.to_s
      end

    end

  end
end
