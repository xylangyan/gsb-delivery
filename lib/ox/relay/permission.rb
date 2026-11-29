module Ox
  module Relay
    # The follow rules for one area. A ref may only be followed when both its
    # actual namespace URI and its target document number are allowed. A ref
    # that is not allowed is left untouched in the equipment XML.
    class Permission
      attr_reader :uris, :docs

      def initialize(uris: [], docs: [])
        @uris = Array(uris).map(&:to_s).sort.freeze
        @docs = Array(docs).map(&:to_s).sort.freeze
        freeze
      end

      def self.from(value)
        return value if value.is_a?(Permission)
        return new if value.nil?

        opts = value.each_with_object({}) { |(k, v), h| h[k.to_sym] = v }
        new(
          uris: opts[:uris] || opts[:namespaces] || opts[:namespace_uris] || [],
          docs: opts[:docs] || opts[:documents] || opts[:tickets] || []
        )
      end

      def follow_uri?(uri)
        @uris.include?(uri.to_s)
      end

      def follow_doc?(doc)
        @docs.include?(doc.to_s)
      end

      def ==(other)
        other.is_a?(Permission) && @uris == other.uris && @docs == other.docs
      end
      alias eql? ==

      def hash
        [@uris, @docs].hash
      end

      DECLINE = new.freeze
    end
  end
end
