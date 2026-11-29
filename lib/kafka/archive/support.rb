# frozen_string_literal: true

require "json"
require "time"

module Kafka
  module Archive
    # Internal parsing helpers shared by the archive manifest, snapshot, and
    # announcement models. The formats are intentionally permissive: callers
    # can use Ruby hashes, JSON, or (when psych is available) YAML.
    module Support
      module_function

      TRUE_VALUES = [true, "true", "yes", "y", "1", 1].freeze
      FALSE_VALUES = [false, "false", "no", "n", "0", 0].freeze

      def load_data(source)
        case source
        when nil
          nil
        when Hash, Array
          source
        when String
          string = source
          stripped = string.lstrip
          if stripped.start_with?("{", "[")
            JSON.parse(string)
          elsif file_path?(string)
            parse_document(File.read(string))
          else
            parse_document(string)
          end
        else
          if source.respond_to?(:read)
            parse_document(source.read)
          else
            source
          end
        end
      end

      def parse_document(string)
        stripped = string.lstrip
        return JSON.parse(string) if stripped.start_with?("{", "[")

        begin
          require "yaml"
          data = YAML.safe_load(string, permitted_classes: [Symbol, Time], aliases: true)
          return data unless data.nil?
        rescue LoadError, StandardError
          # Fall through to JSON for a useful error below.
        end

        JSON.parse(string)
      end

      def file_path?(string)
        return false if string.include?("\n")
        return false if string.bytesize > 4096

        File.file?(string)
      rescue ArgumentError
        false
      end

      def fetch(hash, *keys, default: nil)
        return default unless hash.respond_to?(:[])

        keys.each do |key|
          value =
            if hash.is_a?(Hash)
              hash.key?(key) ? hash[key] : hash[key.to_s]
            else
              hash[key] rescue nil
            end
          return value unless value.nil?
        end

        default
      end

      def fetch_present(hash, *keys)
        return [false, nil] unless hash.respond_to?(:[])

        keys.each do |key|
          if hash.is_a?(Hash)
            return [true, hash[key]] if hash.key?(key)
            string_key = key.to_s
            return [true, hash[string_key]] if hash.key?(string_key)
          else
            value = hash[key] rescue nil
            return [true, value] unless value.nil?
          end
        end

        [false, nil]
      end

      def truthy?(value)
        return false if value.nil?
        return value if value == true || value == false

        TRUE_VALUES.include?(value) || (value.respond_to?(:to_s) && TRUE_VALUES.include?(value.to_s.downcase))
      end

      def falsey?(value)
        return false if value.nil?
        return true if value == false

        FALSE_VALUES.include?(value) || (value.respond_to?(:to_s) && FALSE_VALUES.include?(value.to_s.downcase))
      end

      def normalize_status(value)
        return :pending if value.nil?

        status = value.to_s.strip.downcase.tr("-", "_").tr(" ", "_")
        case status
        when "commit", "committed", "committed_ok", "complete", "completed", "done", "success", "succeeded", "ok"
          :committed
        when "abort", "aborted", "rollback", "rolled_back", "cancel", "cancelled", "canceled", "failed", "discarded"
          :aborted
        when "open", "pending", "in_progress", "in_transaction", "prepared", "prepare", "started", "unknown"
          :pending
        else
          :pending
        end
      end

      def normalize_topic(topic)
        return nil if topic.nil?

        topic = topic.to_s if topic.is_a?(Symbol)
        return nil if topic.respond_to?(:empty?) && topic.empty?

        topic
      end

      def normalize_partition(partition)
        return nil if partition.nil?
        return partition if partition.is_a?(Integer)

        string = partition.to_s.strip
        return string.to_i if string.match?(/\A-?\d+\z/)
        return string[1..].to_i if string.match?(/\AP\d+\z/)
        return string[1..].to_i if string.match?(/\Ap\d+\z/)

        partition
      end

      def partition_key(topic, partition)
        [normalize_topic(topic), normalize_partition(partition)]
      end

      def parse_partition_key(key, default_topic: nil)
        case key
        when Array
          [normalize_topic(key[0]) || default_topic, normalize_partition(key[1])]
        when Integer
          [normalize_topic(default_topic), key]
        when Hash
          topic = fetch(key, :topic, :topic_name, default: default_topic)
          partition = fetch(key, :partition, :partition_id, :index)
          [normalize_topic(topic), normalize_partition(partition)]
        else
          string = key.to_s.strip
          if (match = string.match(/\A(?:p|P)(\d+)\z/))
            [normalize_topic(default_topic), match[1].to_i]
          elsif string.match?(/\A-?\d+\z/)
            [normalize_topic(default_topic), string.to_i]
          elsif string.include?(":")
            topic, partition = split_at_last(string, ":")
            [normalize_topic(topic), normalize_partition(partition)]
          elsif string.include?("/")
            topic, partition = split_at_last(string, "/")
            [normalize_topic(topic), normalize_partition(partition)]
          else
            [normalize_topic(default_topic), normalize_partition(string)]
          end
        end
      end

      # Range helper used for both explicit offsets and cleaned-up ranges.
      class OffsetRange
        attr_reader :first_offset, :last_offset

        def initialize(first_offset:, last_offset: nil)
          first = Support.integer(first_offset)
          last = last_offset.nil? ? first : Support.integer(last_offset)
          raise ArgumentError, "offset must not be nil" if first.nil? || last.nil?

          first, last = last, first if last < first
          @first_offset = first
          @last_offset = last
        end

        def offset
          @first_offset
        end

        def covers?(offset)
          value = Support.integer(offset)
          !value.nil? && value >= @first_offset && value <= @last_offset
        end

        def each_offset
          return enum_for(:each_offset) unless block_given?

          (@first_offset..@last_offset).each { |offset| yield offset }
        end

        def to_a
          (@first_offset..@last_offset).to_a
        end

        def to_h
          { first_offset: @first_offset, last_offset: @last_offset }
        end

        def ==(other)
          other.respond_to?(:first_offset) &&
            other.respond_to?(:last_offset) &&
            other.first_offset == first_offset &&
            other.last_offset == last_offset
        end
      end

      def integer(value)
        return value if value.is_a?(Integer)
        return nil if value.nil?

        string = value.to_s
        return string.to_i if string.match?(/\A-?\d+\z/)

        nil
      end

      def parse_ranges(value)
        return [] if value.nil?

        values = value.is_a?(Array) ? value : [value]

        values.flat_map do |entry|
          case entry
          when OffsetRange
            [entry]
          when Integer
            [OffsetRange.new(first_offset: entry)]
          when Range
            [OffsetRange.new(first_offset: entry.begin, last_offset: entry.end)]
          when Array
            if entry.length == 2 && entry.all? { |v| integer(v) }
              [OffsetRange.new(first_offset: entry[0], last_offset: entry[1])]
            else
              entry.map { |v| OffsetRange.new(first_offset: v) }
            end
          when Hash
            first = fetch(entry, :first_offset, :first, :from, :start, :offset, :position)
            last = fetch(entry, :last_offset, :last, :to, :end, :end_offset)
            if first.nil? && fetch(entry, :offsets, :positions)
              parse_ranges(fetch(entry, :offsets, :positions))
            elsif first.nil? && last.nil?
              []
            else
              [OffsetRange.new(first_offset: first, last_offset: last)]
            end
          else
            number = integer(entry)
            number.nil? ? [] : [OffsetRange.new(first_offset: number)]
          end
        end
      end

      # Parse a list of discrete offsets. Unlike {#parse_ranges}, a two-element
      # array is treated as two separate offsets unless it is wrapped in a hash
      # with explicit first/last keys.
      def parse_offsets(value)
        return [] if value.nil?

        values = value.is_a?(Array) ? value : [value]

        values.flat_map do |entry|
          case entry
          when OffsetRange
            [entry]
          when Integer
            [OffsetRange.new(first_offset: entry)]
          when Range
            [OffsetRange.new(first_offset: entry.begin, last_offset: entry.end)]
          when Array
            # `[first, last]` is an inclusive range when both ends are offsets.
            if entry.length == 2 && entry.all? { |item| integer(item) }
              [OffsetRange.new(first_offset: entry[0], last_offset: entry[1])]
            else
              entry.flat_map { |item| parse_offsets(item) }
            end
          when Hash
            first = fetch(entry, :first_offset, :first, :from, :start)
            last = fetch(entry, :last_offset, :last, :to, :end)
            if !first.nil?
              [OffsetRange.new(first_offset: first, last_offset: last)]
            elsif fetch(entry, :offsets, :positions)
              parse_offsets(fetch(entry, :offsets, :positions))
            elsif !fetch(entry, :offset, :position).nil?
              [OffsetRange.new(first_offset: fetch(entry, :offset, :position))]
            else
              []
            end
          else
            number = integer(entry)
            number.nil? ? [] : [OffsetRange.new(first_offset: number)]
          end
        end
      end

      def ranges_cover?(ranges, offset)
        ranges.any? { |range| range.covers?(offset) }
      end

      def sum_ranges(ranges)
        ranges.flat_map(&:to_a)
      end

      def split_at_last(string, separator)
        index = string.rindex(separator)
        return [string, nil] if index.nil?

        [string[0...index], string[(index + separator.length)..-1]]
      end

      def key_label(topic, partition)
        topic.nil? ? "P#{partition}" : "#{topic}/#{partition}"
      end

      # Internal helper for constructors that accept either a positional
      # options hash or keyword arguments.
      def merge_options(options, keywords)
        base = options.is_a?(Hash) ? options : {}
        return base if keywords.nil? || keywords.empty?

        base.merge(keywords)
      end

      # Flattens nested topic/partition maps into `[[topic, partition], value]`
      # entries. A map such as `{"topic" => {0 => x, 1 => y}}` and a flat map
      # such as `{"topic/0" => x, "P1" => y}` both work.
      def flatten_partition_map(collection, default_topic: nil)
        entries = []

        case collection
        when Hash
          collection.each do |key, value|
            topic, partition = partition_key_from_key(key, default_topic)

            if partition.nil? && value.is_a?(Hash) && nested_partition_map?(value)
              value.each do |nested_key, nested_value|
                nested_topic, nested_partition = partition_key_from_key(nested_key, topic)
                entries << [[nested_topic, nested_partition], nested_value]
              end
            elsif partition.nil?
              entries << [[topic, default_partition_for(value)], value]
            else
              entries << [[topic, partition], value]
            end
          end
        end

        entries
      end

      def partition_key_from_key(key, default_topic = nil)
        case key
        when Integer
          [default_topic, key]
        when Array
          [normalize_topic(key[0]) || default_topic, normalize_partition(key[1])]
        when Hash
          [normalize_topic(fetch(key, :topic, :topic_name, default: default_topic)),
           normalize_partition(fetch(key, :partition, :partition_id, :index))]
        else
          string = key.to_s.strip

          if string.match?(/\A(?:p|P)\d+\z/) || string.match?(/\A-?\d+\z/)
            [default_topic, normalize_partition(string)]
          elsif (match = string.match(%r{\A(.+)[/:](\d+)\z}))
            [normalize_topic(match[1]), match[2].to_i]
          else
            [normalize_topic(string), nil]
          end
        end
      end

      def nested_partition_map?(value)
        return false unless value.is_a?(Hash)
        return false if snapshot_fields?(value)

        value.keys.any? do |key|
          key.is_a?(Integer) ||
            key.to_s.match?(/\A(?:p|P)?\d+\z/) ||
            (key.to_s.include?("/") && key.to_s.match?(%r{/\d+\z}))
        end
      end

      def partition_key_like?(key)
        case key
        when Integer
          true
        when Symbol
          key.to_s.match?(/\A(?:p|P)?\d+\z/)
        else
          key.to_s.strip.match?(/\A(?:p|P)?\d+\z/)
        end
      end

      # Converts the `partitions` field of a transaction into a list of
      # `[[topic, partition], offsets]` entries. Supported shapes include:
      #
      #   { 0 => [1, 2], 1 => 3 }
      #   { "topic" => { 0 => [1, 2], 1 => 3 } }
      #   { "topic/0" => [1, 2] }
      #   [{ topic: "topic", partition: 0, offsets: [1, 2] }]
      #
      # An entry may also carry its own producer id/epoch.
      def extract_partition_entries(value, default_topic: nil, default_partition: nil)
        entries = []

        case value
        when nil
          []
        when Array
          value.each do |entry|
            if entry.is_a?(Hash) && Support.partition_entry_hash?(entry)
              entries.concat(extract_partition_entries(entry, default_topic: default_topic,
                                                       default_partition: default_partition))
            else
              entries << [{ topic: default_topic, partition: default_partition }, entry]
            end
          end
        when Hash
          if Support.partition_entry_hash?(value) && !collection_only_hash?(value)
            topic = fetch(value, :topic, :topic_name, default: default_topic)
            partition = fetch(value, :partition, :partition_id, :index, default: default_partition)
            offsets = fetch(value, :offsets, :ranges)
            offsets = { "first_offset" => fetch(value, :first_offset), "last_offset" => fetch(value, :last_offset) } if offsets.nil? && !fetch(value, :first_offset).nil?
            offsets = fetch(value, :offset) if offsets.nil?
            entries << [{ topic: topic, partition: partition }, offsets]
            return entries
          end

          collection_key = %i[positions records entries].find { |key| fetch_present(value, key).first }
          if collection_key
            return extract_partition_entries(
              fetch(value, collection_key),
              default_topic: fetch(value, :topic, :topic_name, default: default_topic),
              default_partition: fetch(value, :partition, :partition_id, default: default_partition)
            )
          end

          value.each do |key, entry|
            topic, partition = partition_key_from_key(key, default_topic)
            partition = default_partition if partition.nil?

            if entry.is_a?(Hash) && Support.partition_entry_hash?(entry)
              key_topic, key_partition = partition_key_from_key(key, topic)
              entries.concat(extract_partition_entries(
                entry,
                default_topic: fetch(entry, :topic, :topic_name, default: key_topic),
                default_partition: fetch(entry, :partition, :partition_id, :index,
                                         default: key_partition || partition)
              ))
            elsif entry.is_a?(Hash) && nested_partition_map?(entry)
              entries.concat(extract_partition_entries(entry, default_topic: topic))
            else
              entries << [{ topic: topic, partition: partition }, entry]
            end
          end
        else
          entries << [{ topic: default_topic, partition: default_partition }, value]
        end

        entries
      end

      def collection_only_hash?(value)
        return false unless value.is_a?(Hash)

        !fetch_present(value, :topic, :topic_name, :partition, :partition_id, :index).first &&
          fetch_present(value, :positions, :records, :entries).first &&
          !fetch_present(value, :offsets, :ranges, :first_offset, :last_offset, :offset).first
      end

      def snapshot_fields?(value)
        return false unless value.is_a?(Hash)

        fetch_present(
          value,
          :records, :messages, :offsets, :ranges, :read_ranges, :cleanup_holes,
          :highwater_mark_offset, :last_stable_offset, :status, :committed, :aborted,
          :first_offset, :last_offset, :positions
        ).first
      end

      def partition_entry_hash?(value)
        return false unless value.is_a?(Hash)

        fetch_present(
          value, :topic, :topic_name, :partition, :partition_id, :index,
          :offsets, :positions, :records, :ranges, :first_offset, :last_offset,
          :offset
        ).first
      end

      def default_partition_for(_value)
        0
      end
    end
  end
end
