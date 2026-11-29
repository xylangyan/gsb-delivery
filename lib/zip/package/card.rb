# frozen_string_literal: true

require 'zlib'

module Zip
  module Package
    # A claim card delivered to one receiving machine.
    #
    # +key+ is the caller's stable identifier for the card. +content+ is
    # delivered byte-for-byte. +options+ lists approved name pairings. An
    # empty option list means the card has no approved names and cannot be
    # selected.
    class Card
      attr_reader :key, :content, :options

      def initialize(key:, content:, options:)
        @key = key
        @content = content.to_s.b
        @options = options.map do |option|
          option.kind_of?(NameOption) ? option : NameOption.new(**option)
        end.freeze
        freeze
      end

      def crc
        Zlib.crc32(@content)
      end

      def to_h
        { key: @key, content: @content, options: @options }
      end

      def inspect
        "#<#{self.class.name} #{@key.inspect} options=#{@options.size}>"
      end
    end
  end
end
