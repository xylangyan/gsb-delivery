module Dotenv
  module Review
    # Item-by-item check of a review against Dotenv's native parser, for
    # when the reviewed text is actually reopened. Only plain assignments
    # and variable references are compared.
    class Verify
      Mismatch = Data.define(:key, :review, :native)

      attr_reader :index, :native, :native_error, :mismatches

      def self.call(text, env: ENV)
        new(text, env: env)
      end

      def initialize(text, env: ENV)
        @index = Review.index(text, env: env)
        @native = {}
        @native_error = nil
        begin
          @native = Dotenv::Parser.call(text, overwrite: true)
        rescue Dotenv::FormatError => error
          @native_error = error.message
        end
        @mismatches = compute_mismatches
      end

      def match?
        mismatches.empty? && native_error.nil?
      end

      private

      def compute_mismatches
        review_hash = @index.to_h
        (review_hash.keys | @native.keys).filter_map do |key|
          next if review_hash[key] == @native[key]
          Mismatch.new(key: key, review: review_hash[key], native: @native[key])
        end
      end
    end
  end
end
