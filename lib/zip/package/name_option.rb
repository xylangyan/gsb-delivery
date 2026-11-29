# frozen_string_literal: true

module Zip
  module Package
    # One approved pairing of a primary name (stored in the local header and
    # in the central directory's main name) and a B-side Unicode path.
    #
    # +cost+ is the rename price for choosing this option for its card.
    class NameOption
      attr_reader :primary_name, :b_path, :cost

      def initialize(primary_name:, b_path:, cost: 0)
        @primary_name = primary_name.to_s
        @b_path = b_path.to_s
        @cost = Integer(cost)
        if @cost.negative?
          raise InvalidOptionError, "Negative rename cost for #{@primary_name.inspect}"
        end

        @primary_bytes = Package.cp437_bytes(@primary_name)
        @fold = Package.unicode_fold(Package.cp437_decode(@primary_bytes))
        path_bytes = Package.utf8_path_bytes(@b_path)
        @b_path = Package.valid_utf8_path(path_bytes)
        raise InvalidOptionError, "B path #{@b_path.inspect} is not valid UTF-8" unless @b_path

        freeze
      end

      # The exact bytes stored in both the local and central main name.
      attr_reader :primary_bytes

      # Unicode-case-folded form of the CP437-decoded primary name.
      attr_reader :fold

      # The B machine's path for this entry, after applying its 0x7075 rule.
      def b_path_utf8
        @b_path
      end

      def matches_a?(lookup_name)
        @fold == Package.unicode_fold(lookup_name)
      end

      def to_h
        { primary_name: @primary_name, b_path: @b_path, cost: @cost }
      end

      def inspect
        "#<#{self.class.name} #{@primary_name.inspect} -> #{@b_path.inspect} cost=#{@cost}>"
      end
    end
  end
end
