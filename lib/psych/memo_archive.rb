# frozen_string_literal: true

require_relative 'nodes'
require_relative 'visitors'
require_relative 'parser'

module Psych
  # Style planning for human-review memo archives.
  #
  # A note position may be emitted either as a YAML literal block or as a
  # double-quoted scalar.  Literal blocks earn a human-review score, but
  # asking libyaml for +LITERAL+ is only a request: strings containing CR,
  # NUL and similar characters are silently downgraded to double-quoted
  # scalars.  A position therefore counts as literal only after the emitted
  # document has been re-parsed and the real node style inspected.
  #
  # The planner guarantees that:
  #
  # * the whole document round-trips through Psych.safe_load to an equal tree
  #   of Hash, Array and ordinary scalar values,
  # * the emitted UTF-8 YAML fits the given byte budget,
  # * the total review score is maximised, ties being broken by the declared
  #   note path order (the earlier note keeps the literal block),
  # * every position marked +required_literal+ really emits a literal block.
  #
  # When a required literal is impossible, or no readable combination fits
  # the byte budget, ImpossibleArchive is raised and no YAML is returned.
  module MemoArchive
    # A single note designation.
    #
    # +path+ is an array of String mapping keys and Integer sequence indices
    # walking from the document root to a String leaf.  +score+ is awarded
    # only when the emitted node is actually a literal block.  When
    # +required_literal+ is true, an archive is impossible if the position
    # cannot be emitted as a literal block.
    class Note
      attr_reader :path, :score, :required_literal

      def initialize(path, score: 0, required_literal: false)
        unless path.is_a?(Array) && !path.empty? &&
               path.all? { |part| part.is_a?(String) || part.is_a?(Symbol) || part.is_a?(Integer) }
          raise ArgumentError, "note path must be a non-empty array of String/Symbol keys and Integer indices: #{path.inspect}"
        end

        @path = path.map { |part| part.is_a?(Symbol) ? part.to_s : part }
        @score = Integer(score)
        raise ArgumentError, "score must not be negative: #{@score}" if @score.negative?

        @required_literal = required_literal ? true : false
      end
    end

    # The chosen archive.
    class Result
      attr_reader :yaml, :bytesize, :score, :actual_styles, :requested_styles, :combination

      def initialize(yaml, notes, actual_styles, requested_styles)
        @yaml = yaml
        @bytesize = yaml.bytesize
        @actual_styles = actual_styles
        @requested_styles = requested_styles
        @combination = notes.to_h { |note| [note.path, actual_styles[note.path] == Nodes::Scalar::LITERAL ? :literal : :double_quoted] }
        @score = notes.sum { |note| actual_styles[note.path] == Nodes::Scalar::LITERAL ? note.score : 0 }
      end

      # Paths whose emitted node is really a literal block.
      def literal_paths
        @combination.select { |_, style| style == :literal }.keys
      end

      # Designated paths whose emitted node is really double-quoted.
      def double_quoted_paths
        @combination.select { |_, style| style == :double_quoted }.keys
      end

      def literal?(path)
        @combination[path] == :literal
      end

      def to_s
        @yaml
      end
    end

    # Raised when no formal archive can be produced.  +reasons+ is an array
    # of +{path:, kind:, message:}+ hashes, one per failed requirement plus
    # an optional byte-budget entry.
    class ImpossibleArchive < StandardError
      attr_reader :reasons

      def initialize(reasons)
        @reasons = reasons
        super(reasons.map { |reason| reason[:message] }.join('; '))
      end
    end

    class << self
      # Build the best archive for +data+ under +byte_limit+.
      #
      # +notes+ is an array of MemoArchive::Note objects (or hashes of their
      # keyword arguments) in the declared tie-break order.  Returns a
      # MemoArchive::Result or raises MemoArchive::ImpossibleArchive.
      def archive(data, notes:, byte_limit:)
        limit = Integer(byte_limit)
        raise ArgumentError, "byte_limit must be positive: #{limit}" if limit <= 0

        note_list = notes.map do |note|
          note.is_a?(Note) ? note : Note.new(note.fetch(:path),
                                             score: note.fetch(:score, 0),
                                             required_literal: note.fetch(:required_literal, false))
        end
        duplicate = note_list.map(&:path).tally.select { |_, count| count > 1 }.keys
        raise ArgumentError, "duplicate note paths: #{duplicate.inspect}" if duplicate.any?

        validate_data!(data)
        data = utf8_copy(data)
        note_index = {}
        note_list.each_with_index do |note, index|
          leaf = dig_value(data, note.path)
          unless leaf.is_a?(String)
            raise ArgumentError, "note path #{note.path.inspect} does not reach a String leaf"
          end
          note_index[note.path] = index
        end

        required_indexes = note_list.each_index.select { |index| note_list[index].required_literal }
        plain_safe = plain_safe_paths(data, note_index)

        character_failures = required_indexes.filter_map do |index|
          required_literal_failure(data, note_list, note_index, index, plain_safe)
        end
        raise ImpossibleArchive.new(character_failures) if character_failures.any?

        baseline = render(data, note_list, note_index,
                          Array.new(note_list.size, Nodes::Scalar::DOUBLE_QUOTED), plain_safe)
        minimum_bytes = baseline ? baseline.bytesize : nil

        best = nil
        minimum_required_bytes = nil
        (0...(1 << note_list.size)).each do |mask|
          choices = note_list.each_index.map do |index|
            mask[index].zero? ? Nodes::Scalar::DOUBLE_QUOTED : Nodes::Scalar::LITERAL
          end
          next unless required_indexes.all? { |index| choices[index] == Nodes::Scalar::LITERAL }

          candidate = render(data, note_list, note_index, choices, plain_safe)
          next unless candidate
          next unless required_indexes.all? { |index| candidate.actual_styles[note_list[index].path] == Nodes::Scalar::LITERAL }

          minimum_required_bytes = [minimum_required_bytes, candidate.bytesize].compact.min
          next if candidate.bytesize > limit

          best = candidate if better?(candidate, best, note_list)
        end

        unless best
          detail = minimum_required_bytes || minimum_bytes
          suffix = detail ? "（满足必选字面块最少需要 #{detail} 字节）" : '（不存在任何可被 Psych.safe_load 原样读回的发射结果）'
          reason = {
            path: nil,
            kind: :byte_limit,
            message: "字节限额 #{limit} 放不下任何可被 Psych.safe_load 原样读回的合法组合#{suffix}"
          }
          raise ImpossibleArchive.new([reason])
        end

        best
      end

      # Walk a parsed Psych node tree (Document or the root node) following
      # the same path convention as Note.
      def dig_node(node, path)
        current = node.is_a?(Nodes::Document) ? node.children.first : node
        path.each do |key|
          case current
          when Nodes::Mapping
            pair = current.children.each_slice(2).find do |key_node, _|
              key_node.is_a?(Nodes::Scalar) && key_node.value == key.to_s
            end
            raise ArgumentError, "path not found: #{path.inspect}" unless pair

            current = pair.last
          when Nodes::Sequence
            unless key.is_a?(Integer) && key >= 0 && key < current.children.size
              raise ArgumentError, "path not found: #{path.inspect}"
            end

            current = current.children[key]
          else
            raise ArgumentError, "path not found: #{path.inspect}"
          end
        end
        current
      end

      # Walk the plain Ruby input tree following +path+.
      def dig_value(value, path)
        path.each do |key|
          case value
          when Hash
            raise ArgumentError, "path not found: #{path.inspect}" unless value.key?(key.to_s)

            value = value[key.to_s]
          when Array
            raise ArgumentError, "path not found: #{path.inspect}" unless key.is_a?(Integer) && key >= 0 && key < value.size

            value = value[key]
          else
            raise ArgumentError, "path not found: #{path.inspect}"
          end
        end
        value
      end

      private

      ORDINARY_SCALARS = [String, Integer, Float, TrueClass, FalseClass, NilClass].freeze

      def validate_data!(value)
        case value
        when Hash
          value.each do |key, child|
            unless key.is_a?(String)
              raise ArgumentError, "mapping keys must be Strings so safe_load reproduces the tree: #{key.inspect}"
            end
            check_utf8!(key)
            validate_data!(child)
          end
        when Array
          value.each { |child| validate_data!(child) }
        when *ORDINARY_SCALARS
          check_utf8!(value) if value.is_a?(String)
          if value.is_a?(Float) && !value.finite?
            raise ArgumentError, "non-finite Float cannot be represented in a safe YAML archive: #{value.inspect}"
          end
        else
          raise ArgumentError, "unsupported scalar class #{value.class} at the archive input"
        end
      end

      def check_utf8!(string)
        converted = string.encode(Encoding::UTF_8)
        raise ArgumentError, "all String values must be valid UTF-8: #{string.inspect}" unless converted.valid_encoding?
      rescue EncodingError
        raise ArgumentError, "all String values must be transcodable to UTF-8: #{string.inspect}"
      end

      # Return a deep copy in which every String (keys included) is UTF-8 so
      # the emitted document and every round-trip comparison stay UTF-8.
      def utf8_copy(value)
        case value
        when Hash
          value.to_h { |key, child| [key.encode(Encoding::UTF_8), utf8_copy(child)] }
        when Array
          value.map { |child| utf8_copy(child) }
        when String
          value.encode(Encoding::UTF_8)
        else
          value
        end
      end

      # Emit every String that would use the default (plain) spelling on its
      # own and ask safe_load to read it back.  Strings whose plain spelling
      # changes meaning (e.g. "yes", "123", "null") are recorded so the
      # archive emits them double-quoted instead.  Mapping keys need the same
      # treatment because YAML 1.1 booleans and numbers are plain too.
      def plain_safe_paths(data, note_index)
        safe = {}
        check = lambda do |string|
          stream = Nodes::Stream.new
          document = Nodes::Document.new
          stream.children << document
          document.children << Nodes::Scalar.new(string, nil, nil, true, false, Nodes::Scalar::PLAIN)
          yaml = stream.yaml
          parsed = Psych.parse(yaml)
          node = parsed.children.first
          node.is_a?(Nodes::Scalar) &&
            node.style == Nodes::Scalar::PLAIN &&
            Psych.safe_load(yaml) == string
        rescue Psych::Exception
          false
        end
        walk = lambda do |value, path|
          case value
          when Hash
            value.each do |key, child|
              safe[path + [key]] = check.call(key)
              walk.call(child, path + [key])
            end
          when Array
            value.each_with_index { |child, index| walk.call(child, path + [index]) }
          when String
            safe[path] = check.call(value) unless note_index.key?(path)
          end
        end
        walk.call(data, [])
        safe
      end

      def render(data, notes, note_index, choices, plain_safe)
        root = build_ast(data, [], note_index, choices, plain_safe)
        stream = Nodes::Stream.new
        document = Nodes::Document.new
        stream.children << document
        document.children << root
        yaml = stream.yaml
        return nil unless yaml.encoding == Encoding::UTF_8

        reloaded = Psych.safe_load(yaml)
        return nil unless trees_equal?(reloaded, data)

        parsed = Psych.parse(yaml)
        actual_styles = notes.to_h do |note|
          node = dig_node(parsed, note.path)
          return nil unless node.is_a?(Nodes::Scalar)

          [note.path, node.style]
        end
        requested_styles = notes.to_h { |note| [note.path, choices[note_index[note.path]]] }

        Result.new(yaml, notes, actual_styles, requested_styles)
      rescue Psych::Exception
        nil
      end

      def build_ast(value, path, note_index, choices, plain_safe)
        case value
        when Hash
          mapping = Nodes::Mapping.new
          value.each do |key, child|
            key_path = path + [key]
            mapping.children << if plain_safe.key?(key_path) && !plain_safe[key_path]
                                  Nodes::Scalar.new(key, nil, nil, false, true, Nodes::Scalar::DOUBLE_QUOTED)
                                else
                                  Nodes::Scalar.new(key)
                                end
            mapping.children << build_ast(child, key_path, note_index, choices, plain_safe)
          end
          mapping
        when Array
          sequence = Nodes::Sequence.new
          value.each_with_index do |child, index|
            sequence.children << build_ast(child, path + [index], note_index, choices, plain_safe)
          end
          sequence
        when String
          if (index = note_index[path])
            # (value, anchor, tag, plain, quoted, style): the style argument
            # only lands in the right slot when quoted is passed explicitly.
            Nodes::Scalar.new(value, nil, nil, false, true, choices[index])
          elsif plain_safe.key?(path) && !plain_safe[path]
            Nodes::Scalar.new(value, nil, nil, false, true, Nodes::Scalar::DOUBLE_QUOTED)
          else
            Nodes::Scalar.new(value)
          end
        else
          Nodes::Scalar.new(scalar_text(value))
        end
      end

      def scalar_text(value)
        case value
        when nil then ''
        when true then 'true'
        when false then 'false'
        else value.to_s
        end
      end

      def trees_equal?(actual, expected)
        case expected
        when Hash
          actual.is_a?(Hash) && actual.size == expected.size &&
            expected.all? { |key, child| actual.key?(key) && trees_equal?(actual[key], child) }
        when Array
          actual.is_a?(Array) && actual.size == expected.size &&
            actual.zip(expected).all? { |actual_child, expected_child| trees_equal?(actual_child, expected_child) }
        else
          actual == expected
        end
      end

      def required_literal_failure(data, notes, note_index, index, plain_safe)
        note = notes[index]
        choices = Array.new(notes.size, Nodes::Scalar::DOUBLE_QUOTED)
        choices[index] = Nodes::Scalar::LITERAL
        candidate = render(data, notes, note_index, choices, plain_safe)
        return nil if candidate && candidate.actual_styles[note.path] == Nodes::Scalar::LITERAL

        { path: note.path, kind: literal_blocker_kind(dig_value(data, note.path)), message: literal_blocker_message(note, data) }
      end

      def literal_blocker_kind(string)
        return :empty if string.empty?
        return :carriage_return if string.include?("\r")
        return :trailing_whitespace if string.lines.any? { |line| line.chomp("\n").match?(/[ \t]\z/) }
        return :control_character if string.each_char.any? { |char| control_character?(char) }

        :literal_unsupported
      end

      def control_character?(char)
        ord = char.ord
        ord == 0x7F || (ord < 0x20 && char != "\n" && char != "\t")
      end

      def literal_blocker_message(note, data)
        string = dig_value(data, note.path)
        reason =
          case literal_blocker_kind(string)
          when :carriage_return
            '包含回车符（\r）；YAML 字面块只能保存换行，Psych/libyaml 必然改发双引号，原字符无法以字面块保真'
          when :empty
            '为空字符串，字面层没有可显示的内容，无法形成字面块'
          when :trailing_whitespace
            '含行尾空格，字面块无法保留该空白，Psych/libyaml 会改发双引号'
          when :control_character
            '含字面块无法表示的控制字符，Psych/libyaml 会改发双引号'
          else
            '在当前 Psych/libyaml 发射规则下无法落为实际字面块'
          end
        "必选字面块位置 #{note.path.inspect} 办不到：#{reason}"
      end

      def better?(candidate, best, notes)
        return true if best.nil?
        return true if candidate.score > best.score
        return false if candidate.score < best.score

        first_difference = notes.index do |note|
          candidate.literal?(note.path) != best.literal?(note.path)
        end
        first_difference && candidate.literal?(notes[first_difference].path)
      end
    end
  end
end
