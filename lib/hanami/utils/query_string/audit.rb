# frozen_string_literal: true

require "set"
require "hanami/utils/query_string"

module Hanami
  module Utils
    module QueryString
      # Reconstructs the Ruby hashes behind one-line credentials produced by
      # {QueryString.call} and reconciles them against receiver receipts.
      #
      # A credential line only renders key names (a Symbol key and a String
      # key with the same name are indistinguishable once serialized), so each
      # occurrence keeps its own set of possible key types. Receipts filed by
      # different receivers narrow those possibilities down.
      #
      # The parser is a strict, read-only interpreter for the subset of
      # +#inspect+ output emitted by QueryString: strings (with escapes),
      # integers, floats, true, false, nil and nested arrays of those. Ruby
      # expressions are never evaluated.
      #
      # @api private
      module Audit
        # Raised when a credential line is not well-formed QueryString output.
        class FormatError < ArgumentError; end

        # Raised when a receipt or a type mapping references something that
        # does not exist on the credential.
        class ReferenceError < ArgumentError; end

        # One top-level +key=value+ pair of a credential line, in original order.
        class Entry
          # @return [Integer] zero-based position on the line
          attr_reader :index
          # @return [String] the rendered key name (Symbol/String share it)
          attr_reader :name
          # @return [Object] the reconstructed value literal
          attr_reader :value
          # @return [Array<Symbol>] +:symbol+ and/or +:string+
          attr_reader :possible_types

          def initialize(index, name, value, possible_types = %i[symbol string])
            @index = index
            @name = name
            @value = value
            @possible_types = possible_types.dup.freeze
          end

          # @return [Entry] the same occurrence with its key types narrowed
          def narrow(types)
            types = Array(types).map(&:to_sym)
            invalid = types - %i[symbol string]
            raise ArgumentError, "unknown key type #{invalid.inspect}" unless invalid.empty?
            raise ArgumentError, "at least one key type is required" if types.empty?

            Entry.new(index, name, value, types & possible_types).tap do |entry|
              if entry.possible_types.empty?
                raise ArgumentError, "amendment for occurrence #{index} excludes all remaining types"
              end
            end
          end

          # @param type [Symbol] +:symbol+ or +:string+
          # @return [Object] a Ruby hash key of that type
          def key_for(type)
            type == :symbol ? name.to_sym : name.dup
          end

          def to_s
            "#{index}:#{name}=#{value.inspect}"
          end
        end

        # A reconstruction narrowed to a single key type per occurrence.
        class Interpretation
          # @return [Array<Entry>] the credential entries in original order
          attr_reader :entries
          # @return [Hash{Integer => Symbol}] occurrence index to key type
          attr_reader :type_by_index

          def initialize(entries, type_by_index)
            @entries = entries
            @type_by_index = type_by_index
          end

          # Whether the typed keys form a valid Ruby hash: identical keys
          # (same type AND same literal) may appear only once.
          def valid_hash?
            keys.each_with_object(::Set.new) { |key, seen| return false unless seen.add?(key) }
            true
          end

          # @return [Array<Object>] the typed keys in original order
          def keys
            entries.map { |entry| entry.key_for(type_by_index.fetch(entry.index)) }
          end

          # @return [Hash] the reconstructed Ruby hash
          def to_h
            entries.each_with_object({}) do |entry, hash|
              hash[entry.key_for(type_by_index.fetch(entry.index))] = entry.value
            end
          end

          # @return [Array<String>] human description of each typed occurrence
          def typed_occurrences
            entries.map do |entry|
              type = type_by_index.fetch(entry.index)
              "#{entry.index}:#{type == :symbol ? ":#{entry.name}" : entry.name.inspect}=#{entry.value.inspect}"
            end
          end
        end

        # Strict reader for the inspect subset. Never calls +eval+.
        class InspectReader
          def initialize(source)
            @source = source
            @pos = 0
          end

          def parse
            value = read_value
            skip_spaces
            unless @pos == @source.length
              raise FormatError, "unexpected #{@source[@pos].inspect} at position #{@pos}"
            end

            value
          end

          private

          def read_value
            skip_spaces
            char = @source[@pos]
            case char
            when '"' then read_string
            when "[" then read_array
            when /[0-9-]/ then read_number
            when "t" then read_keyword("true", true)
            when "f" then read_keyword("false", false)
            when "n" then read_keyword("nil", nil)
            else
              raise FormatError, "unsupported value at position #{@pos}"
            end
          end

          def read_keyword(word, value)
            unless @source[@pos, word.length] == word
              raise FormatError, "invalid token at position #{@pos}"
            end

            @pos += word.length
            value
          end

          def read_number
            start = @pos
            @pos += 1 if @source[@pos] == "-"
            unless @source[@pos] =~ /[0-9]/
              raise FormatError, "invalid number at position #{start}"
            end

            while @pos < @source.length && @source[@pos] =~ /[0-9]/
              @pos += 1
            end

            if @source[@pos] == "." && @source[@pos + 1] =~ /[0-9]/
              @pos += 1
              @pos += 1 while @pos < @source.length && @source[@pos] =~ /[0-9]/
              return Float(@source[start...@pos])
            end

            Integer(@source[start...@pos])
          end

          def read_string
            @pos += 1
            buffer = +""
            while @pos < @source.length
              char = @source[@pos]
              @pos += 1
              case char
              when '"' then return buffer
              when "\\" then buffer << read_escape
              else buffer << char
              end
            end
            raise FormatError, "unterminated string"
          end

          def read_escape
            char = @source[@pos]
            raise FormatError, "unterminated escape" if char.nil?

            @pos += 1
            simple = {
              '"' => '"',
              "\\" => "\\",
              "a" => "\a",
              "b" => "\b",
              "e" => "\e",
              "f" => "\f",
              "n" => "\n",
              "r" => "\r",
              "s" => " ",
              "t" => "\t",
              "v" => "\v",
              "0" => "\0"
            }
            return simple.fetch(char) if simple.key?(char)

            case char
            when "x" then read_hex_byte
            when "u" then read_unicode
            else
              raise FormatError, "unsupported escape #{char.inspect}"
            end
          end

          def read_hex_byte
            hex = @source[@pos, 2]
            unless hex&.match?(/\A[0-9a-fA-F]{2}\z/)
              raise FormatError, "invalid hex escape at position #{@pos}"
            end

            @pos += 2
            hex.to_i(16).chr
          end

          def read_unicode
            if @source[@pos] == "{"
              @pos += 1
              codepoints = []
              loop do
                skip_spaces
                raise FormatError, "unterminated unicode escape" if @pos >= @source.length
                break if @source[@pos] == "}"

                codepoints << read_hex_codepoint
              end
              @pos += 1
              codepoints.pack("U*")
            else
              read_hex_codepoint(4).then { |codepoint| [codepoint].pack("U") }
            end
          end

          def read_hex_codepoint(digits = nil)
            start = @pos
            if digits
              hex = @source[@pos, digits]
              unless hex&.match?(/\A[0-9a-fA-F]{#{digits}}\z/)
                raise FormatError, "invalid unicode escape at position #{@pos}"
              end

              @pos += digits
            else
              @pos += 1 while @pos < @source.length && @source[@pos] =~ /[0-9a-fA-F]/
              hex = @source[start...@pos]
              raise FormatError, "empty unicode escape" if hex.empty?
            end

            codepoint = hex.to_i(16)
            unless codepoint <= 0x10FFFF && !(0xD800..0xDFFF).include?(codepoint)
              raise FormatError, "invalid unicode codepoint #{hex}"
            end

            codepoint
          end

          def read_array
            @pos += 1
            items = []
            skip_spaces
            if @source[@pos] == "]"
              @pos += 1
              return items
            end

            loop do
              items << read_value
              skip_spaces
              case @source[@pos]
              when "," then @pos += 1
              when "]"
                @pos += 1
                return items
              else
                raise FormatError, "malformed array at position #{@pos}"
              end
            end
          end

          def skip_spaces
            @pos += 1 while @pos < @source.length && @source[@pos] == " "
          end
        end

        class << self
          # Parses a credential line into ordered entries. Original order and
          # character ranges are preserved, including nil elements of arrays.
          #
          # @param line [String] output of {QueryString.call}
          # @return [Array<Entry>]
          def parse(line)
            raise FormatError, "credential must be a string" unless line.is_a?(::String)
            return [] if line.empty?

            entries = []
            position = 0
            index = 0
            while position < line.length
              name, raw_value, position = next_pair(line, position, index)
              value = InspectReader.new(raw_value).parse
              entries << Entry.new(index, name, value)
              index += 1
            end
            entries
          end

          # Every type assignment (one of :symbol/:string per occurrence) that
          # yields a valid single Ruby hash, with no further constraints.
          #
          # @param entries [Array<Entry>]
          # @return [Array<Interpretation>]
          def interpretations(entries)
            assignments = []
            enumerate(entries, {}, assignments)
            assignments
          end

          # Reconciles a credential against receiver receipts.
          #
          # @param line [String] the credential line
          # @param receipts [Array<Hash>] each receipt has +:receiver+,
          #   +:version+ and +:claims+; each claim has +:business_key+,
          #   +:occurrence+ (entry index actually sourced), +:single_value+
          #   and an optional +:value+ to verify
          # @param type_mappings [Hash] receiver => business key => required
          #   key type (+:symbol+ or +:string+)
          # @param amendments [Hash{Integer => Symbol}] original key types
          #   supplied by later receipts; occurrences are narrowed in place
          # @return [Solution]
          def reconcile(line, receipts, type_mappings = {}, amendments: {})
            entries = apply_amendments(parse(line), amendments)
            rules = build_rules(entries, receipts, type_mappings)
            all_interpretations = interpretations(entries)
            candidates = all_interpretations.select do |interpretation|
              rules.all? { |rule| rule.satisfied_by?(interpretation) }
            end
            Solution.new(line, entries, receipts, rules, candidates, all_interpretations)
          end

          private

          def apply_amendments(entries, amendments)
            amendments.each do |occurrence, type|
              unless occurrence.is_a?(::Integer) && entries[occurrence]
                raise ReferenceError, "amendment references unknown occurrence #{occurrence.inspect}"
              end

              entries[occurrence] = entries[occurrence].narrow(type)
            end
            entries
          end

          def enumerate(entries, chosen, output)
            index = chosen.length
            if index == entries.length
              output << Interpretation.new(entries, chosen.dup)
              return
            end

            entries[index].possible_types.each do |type|
              chosen[index] = type
              enumerate(entries, chosen, output) if hash_compatible?(entries, chosen)
            end
            chosen.delete(index)
          end

          def hash_compatible?(entries, chosen)
            seen = ::Set.new
            chosen.each do |entry_index, type|
              entry = entries[entry_index]
              return false unless seen.add?(entry.key_for(type))
            end
            true
          end

          def next_pair(line, position, index)
            equals = line.index("=", position)
            raise FormatError, "entry #{index} has no = separator" if equals.nil?

            name = line[position...equals]
            raise FormatError, "entry #{index} has an empty key" if name.empty?

            value_start = equals + 1
            value_end = skip_value(line, value_start)
            raw_value = line[value_start...value_end]
            position = value_end
            position += 1 if line[position] == ","
            [name, raw_value, position]
          end

          def skip_value(line, position)
            loop do
              case line[position]
              when '"' then position = skip_string(line, position)
              when "[" then position = skip_array(line, position)
              when nil, "," then return position
              else position += 1
              end
            end
          end

          def skip_string(line, position)
            position += 1
            while position < line.length
              char = line[position]
              position += 1
              position += 1 if char == "\\"
              return position if char == '"'
            end
            raise FormatError, "unterminated string"
          end

          def skip_array(line, position)
            depth = 0
            while position < line.length
              char = line[position]
              if char == '"'
                position = skip_string(line, position)
                next
              end
              position += 1
              depth += 1 if char == "["
              depth -= 1 if char == "]"
              return position if depth.zero?
            end
            raise FormatError, "unterminated array"
          end

          def build_rules(entries, receipts, type_mappings)
            receipts.map.with_index do |receipt, receipt_index|
              receiver = receipt.fetch(:receiver)
              mapping = type_mappings.fetch(receiver) do
                raise ReferenceError, "no type mapping for receiver #{receiver.inspect}"
              end
              ReceiptRule.new(entries, receipt, mapping, receipt_index)
            end
          end
        end

        # Evaluates one receiver receipt for one submission version.
        #
        # A claim names one business alias plus the original occurrences that
        # may actually have supplied it (+:occurrence+ for a single known
        # source or +:occurrences+ for the few possibilities a receipt
        # provides). The first candidate matching the receiver mapping, the
        # claimed value and the single-value requirement is the proven source.
        class ReceiptRule
          def initialize(entries, receipt_attributes, mapping, receipt_index)
            @entries = entries
            @receiver = receipt_attributes.fetch(:receiver)
            @version = receipt_attributes.fetch(:version)
            @claims = receipt_attributes.fetch(:claims)
            @mapping = mapping
            @receipt_index = receipt_index
            validate_references
          end

          attr_reader :receiver, :version, :claims

          def satisfied_by?(interpretation)
            conflicts(interpretation).empty?
          end

          # Human-readable reasons for every unfulfillable claim, or an empty array.
          def conflicts(interpretation)
            @claims.filter_map do |claim|
              next if matching_entry(claim, interpretation)

              reasons = candidate_entries(claim).map do |entry|
                "occurrence #{entry.index}: #{failure_reason(claim, entry, interpretation)}"
              end
              "receipt #{@receipt_index} (#{@receiver.inspect}, version #{@version.inspect}) " \
                "claim #{claim.inspect} has no compatible source; #{reasons.join('; ')}"
            end
          end

          # @return [Entry, nil] the occurrence actually sourced for the claim
          def matching_entry(claim, interpretation)
            candidate_entries(claim).find do |entry|
              failure_reason(claim, entry, interpretation).nil?
            end
          end

          # @return [Array<Integer>] every occurrence the receipt offers for a claim
          def candidate_indices(claim)
            values = claim.key?(:occurrences) ? claim.fetch(:occurrences) : [claim.fetch(:occurrence)]
            values.map { |index| Integer(index) }
          end

          private

          def candidate_entries(claim)
            candidate_indices(claim).map { |index| @entries.fetch(index) }
          end

          def validate_references
            @claims.each do |claim|
              candidate_indices(claim).each do |occurrence|
                unless occurrence >= 0 && occurrence < @entries.length
                  raise ReferenceError,
                        "receipt #{@receipt_index} references unknown occurrence #{occurrence.inspect}"
                end
              end
              unless @mapping.key?(claim.fetch(:business_key))
                raise ReferenceError,
                      "receiver #{@receiver.inspect} has no mapping for " \
                      "business key #{claim[:business_key].inspect}"
              end
            end
          end

          def failure_reason(claim, entry, interpretation)
            expected_type = @mapping.fetch(claim.fetch(:business_key))
            actual_type = interpretation.type_by_index.fetch(entry.index)
            unless actual_type == expected_type
              return "occurrence #{entry.index} (#{entry.name}) is #{actual_type}, " \
                     "mapping requires #{expected_type}"
            end

            if claim.key?(:value) && entry.value != claim.fetch(:value)
              return "value is #{entry.value.inspect}, receipt claims #{claim.fetch(:value).inspect}"
            end

            if claim.fetch(:single_value) && entry.value.is_a?(::Array)
              return "single value required but delivered the array #{entry.value.inspect}; " \
                     "nil elements are still provided items"
            end

            nil
          end
        end

        # Outcome of a reconciliation. All receipts of one submission share
        # the interpretation they are evaluated against, so a single
        # occurrence can never carry different original key types per
        # receiver; disagreeing mappings simply produce no joint solution.
        class Solution
          def initialize(line, entries, receipt_attributes, rules, candidates, all_interpretations)
            @line = line
            @entries = entries
            @receipt_attributes = receipt_attributes
            @rules = rules
            @candidates = candidates
            @all_interpretations = all_interpretations
          end

          attr_reader :line, :entries, :rules, :candidates

          # Interpretations satisfying every receipt and every amendment.
          def solutions
            @candidates
          end

          def satisfiable?
            !solutions.empty?
          end

          # Data-serializable result: jointly possible interpretations with
          # provenance, or concrete conflict receipts for every candidate.
          def report
            if satisfiable?
              solutions.map do |interpretation|
                {
                  "status" => "possible",
                  "typed_occurrences" => interpretation.typed_occurrences,
                  "hash" => render_hash(interpretation.to_h),
                  "provenance" => provenance(interpretation)
                }
              end
            else
              @all_interpretations.map do |interpretation|
                {
                  "status" => "conflict",
                  "typed_occurrences" => interpretation.typed_occurrences,
                  "conflicts" => @rules.flat_map { |rule| rule.conflicts(interpretation) }
                }
              end
            end
          end

          private

          def provenance(interpretation)
            @rules.map do |rule|
              {
                "receiver" => rule.receiver,
                "version" => rule.version,
                "sources" => rule.claims.map do |claim|
                  entry = rule.matching_entry(claim, interpretation)
                  {
                    "business_key" => claim.fetch(:business_key),
                    "candidate_occurrences" => rule.candidate_indices(claim),
                    "chosen_occurrence" => entry.index,
                    "key_type" => interpretation.type_by_index.fetch(entry.index),
                    "value" => render_value(entry.value)
                  }
                end
              }
            end
          end

          # JSON object keys are always strings, so a hash is rendered as an
          # ordered list of key/value pairs to preserve both original order
          # and the Symbol versus String key distinction.
          def render_hash(hash)
            hash.map { |key, value| { "key" => render_value(key), "value" => render_value(value) } }
          end

          def render_value(value)
            case value
            when ::Hash
              value.map { |key, item| { "key" => render_value(key), "value" => render_value(item) } }
            when ::Array then value.map { |item| render_value(item) }
            when ::Symbol then { "ruby_symbol" => value.name }
            else value
            end
          end
        end
      end
    end
  end
end
