# frozen_string_literal: true

require "json"
require "fileutils"

module PublicSuffix
  module Release

    # Format-tolerant loading and report writing for the release pipeline.
    #
    # Supported rule/sign-off/batch inputs:
    #   * JSON array of records or a scenario envelope object
    #   * JSON Lines (one record per line)
    #   * CSV with a header row
    #   * PSL-ish text for rules (`rule` or `rule<TAB>cost<TAB>section`)
    #   * plain text one host per line for batches
    module ReleaseIO

      module_function

      def read_input(path)
        return $stdin.read if path.nil? || path == "-"

        File.read(path, encoding: Encoding::UTF_8)
      end

      def load_rules(path_or_data)
        records = load_records(path_or_data, kind: :rules)
        records.map { |record| RuleSpec.coerce(record) }
      end

      def load_signoff(path_or_data)
        records = load_records(path_or_data, kind: :signoff)
        records.map { |record| SignOffRow.coerce(record) }
      end

      def load_hosts(path_or_data)
        if path_or_data.is_a?(Array)
          return path_or_data.map { |item| item.is_a?(Hash) ? host_from_record(item) : item.to_s }
        end

        data = path_or_data.is_a?(String) && File.file?(path_or_data) ? read_input(path_or_data) : path_or_data.to_s
        trimmed = data.strip
        if trimmed.start_with?("[")
          JSON.parse(trimmed).map do |item|
            item.is_a?(Hash) ? host_from_record(item) : item.to_s
          end
        elsif trimmed.start_with?("{")
          parsed = JSON.parse(trimmed)
          envelope_hosts(parsed)
        else
          data.each_line.map { |line| line.strip }.reject { |line| line.empty? || line.start_with?("//") }
        end
      end

      def load_scenario(path)
        data = read_input(path)
        parsed = JSON.parse(data)
        raise ArgumentError, "scenario must be a JSON object" unless parsed.is_a?(Hash)

        rules_data = parsed["rules"] || parsed["candidates"] || parsed["rulebook"] || parsed["sources"]
        signoff_data = parsed["signoff"] || parsed["sign_off"] || parsed["sign_off_rows"] ||
                       parsed["rows"] || parsed["cases"] || parsed["acceptance"]
        batch_data = parsed["batch"] || parsed["hosts"] || parsed["pre_release"] || parsed["receipt_batch"]

        {
          rules: rules_data ? load_rules(rules_data) : [],
          signoff: signoff_data ? load_signoff(signoff_data) : [],
          batch: batch_data ? load_hosts(batch_data) : []
        }
      rescue JSON::ParserError => e
        raise ArgumentError, "invalid scenario JSON: #{e.message}"
      end

      def write_json(path, object)
        path = File.expand_path(path)
        FileUtils.mkdir_p(File.dirname(path))
        File.write(path, JSON.pretty_generate(object), encoding: Encoding::UTF_8)
        path
      end

      def write_jsonl(path, rows)
        path = File.expand_path(path)
        FileUtils.mkdir_p(File.dirname(path))
        File.open(path, "w", encoding: Encoding::UTF_8) do |file|
          rows.each { |row| file.puts(JSON.generate(row.is_a?(Hash) ? row : row.to_h)) }
        end
        path
      end

      def write_text(path, text)
        path = File.expand_path(path)
        FileUtils.mkdir_p(File.dirname(path))
        File.write(path, text, encoding: Encoding::UTF_8)
        path
      end

      # ---- record loading -------------------------------------------------

      def load_records(path_or_data, kind:)
        if path_or_data.is_a?(Array)
          return path_or_data
        end

        if path_or_data.is_a?(Hash)
          return extract_envelope(path_or_data, kind)
        end

        text = path_or_data.is_a?(String) && File.file?(path_or_data) ? read_input(path_or_data) : path_or_data.to_s
        format = detect_format(text, path_or_data)

        case format
        when :json_array
          value = JSON.parse(text)
          value.is_a?(Array) ? value : [value]
        when :json_object
          extract_envelope(JSON.parse(text), kind)
        when :jsonl
          text.each_line.filter_map do |line|
            line = line.strip
            next if line.empty? || line.start_with?("//")

            JSON.parse(line)
          end
        when :csv
          parse_csv(text)
        when :psl_text
          parse_psl_text(text, kind)
        else
          raise ArgumentError, "unsupported input format for #{kind}: #{path_or_data.inspect}"
        end
      rescue JSON::ParserError => e
        raise ArgumentError, "invalid JSON input: #{e.message}"
      end

      def detect_format(text, path_or_data)
        path = path_or_data.is_a?(String) && File.file?(path_or_data) ? path_or_data : nil
        extension = path ? File.extname(path).downcase : ""
        stripped = text.strip

        case extension
        when ".json"
          stripped.start_with?("[") ? :json_array : :json_object
        when ".jsonl", ".ndjson"
          :jsonl
        when ".csv"
          :csv
        when ".txt", ".dat", ".list", ".psl"
          looks_like_csv?(text) ? :csv : :psl_text
        else
          if stripped.start_with?("[")
            :json_array
          elsif stripped.start_with?("{")
            # Could be a single JSON record or an envelope.
            begin
              parsed = JSON.parse(stripped)
              parsed.is_a?(Hash) && envelope_for_kind?(parsed) ? :json_object : :json_object
            rescue JSON::ParserError
              :jsonl
            end
          elsif stripped.each_line.any? { |line| line =~ /,/ } && looks_like_csv?(text)
            :csv
          else
            :psl_text
          end
        end
      end

      def envelope_for_kind?(hash)
        hash.keys.any? { |key| key.to_s =~ /rule|candidate|sign|row|case/ }
      end

      def extract_envelope(hash, kind)
        keys =
          case kind
          when :rules then %w[rules candidates rulebook sources approved_rules]
          when :signoff then %w[signoff sign_off sign_off_rows rows cases acceptance expectations]
          end
        key = keys.find { |candidate| hash.key?(candidate) }
        return hash[key] if key && hash[key].is_a?(Array)

        [hash]
      end

      def parse_csv(text)
        rows = CsvLike.parse(text)
        return [] if rows.empty?

        headers = rows.first
        rows.drop(1).map do |cells|
          headers.each_with_index.with_object({}) do |(header, index), out|
            value = cells[index]
            out[header.to_s.strip] = value unless value.nil? || value.to_s.empty?
          end
        end
      end

      # Minimal RFC-4180-ish CSV reader (quoted fields, doubled quotes,
      # embedded commas) so the release tool needs no external csv gem.
      module CsvLike

        module_function

        def parse(text)
          rows = []
          row = []
          field = +""
          in_quotes = false
          chars = text.each_char.to_a
          index = 0

          while index < chars.size
            char = chars[index]

            if in_quotes
              if char == '"'
                if chars[index + 1] == '"'
                  field << '"'
                  index += 2
                  next
                else
                  in_quotes = false
                  index += 1
                  next
                end
              else
                field << char
                index += 1
                next
              end
            elsif char == '"'
              in_quotes = true
              index += 1
            elsif char == ","
              row << field
              field = +""
              index += 1
            elsif char == "\n"
              row << field
              rows << row
              row = []
              field = +""
              index += 1
            elsif char == "\r"
              index += 1
            else
              field << char
              index += 1
            end
          end

          if !field.empty? || !row.empty?
            row << field
            rows << row
          end

          rows.reject { |cells| cells.size == 1 && cells.first.to_s.strip.empty? }
        end

        def parse_line(line)
          parse(line).first || []
        end

      end

      # Rule text lines, optionally followed by tab-separated cost and section.
      def parse_psl_text(text, kind)
        section = PUBLIC
        records = []
        text.each_line do |raw_line|
          line = raw_line.strip
          next if line.empty?

          if line.include?(BookWriter::PRIVATE_BEGIN)
            section = PRIVATE
            next
          end
          next if line.start_with?("//")

          if kind == :rules
            parts = line.split(/\t+/).reject(&:empty?)
            pattern = parts[0]
            record = { "rule" => pattern, "section" => section.to_s }
            record["cost"] = parts[1] if parts[1]
            record["section"] = parts[2] if parts[2]
            records << record
          else
            records << { "host" => line }
          end
        end
        records
      end

      def looks_like_csv?(text)
        first_line = text.each_line.find { |line| !line.strip.empty? } || ""
        headers = CsvLike.parse_line(first_line) rescue nil
        return false unless headers && headers.size > 1

        header_names = headers.map(&:to_s).downcase
        header_names.any? { |name| name =~ /host|rule|suffix|domain|cost|section|caliber|registrable/ }
      end

      def looks_like_path?(value)
        value.is_a?(String) && File.file?(value)
      end

      def envelope_hosts(hash)
        key = %w[batch hosts pre_release receipt_batch names].find { |candidate| hash.key?(candidate) }
        value = key ? hash[key] : nil
        return [] unless value.is_a?(Array)

        value.map { |item| item.is_a?(Hash) ? host_from_record(item) : item.to_s }
      end

      def host_from_record(record)
        %w[host name hostname domain fqdn].each do |key|
          return record[key].to_s if record.key?(key) && !record[key].nil?
        end
        record.to_s
      end

    end

  end
end
