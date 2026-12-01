module Roo
  module Xls
    # Interprets Excel number-format strings.
    #
    # Classic XLS stores every cell as a number; the number format decides
    # whether that number is a plain quantity, a clock time, a date or an
    # accumulated elapsed duration. A bracketed time unit such as `[h]`
    # marks a cumulative duration (serial 1.25 with `[h]:mm:ss` renders as
    # `30:00:00`). The same letters enclosed in double quotes are literal
    # text and must not be recognised as format codes.
    module NumberFormat
      SECONDS_PER_DAY = 24 * 60 * 60

      CUMULATIVE_UNIT = /\[(h{1,2}|m{1,2}|s{1,2})\]/i
      DATE_TIME_CODE = /[hmsYMD]/
      NUMBER_PLACEHOLDER = /([#]|0+)/

      module_function

      # True when the active (non-literal) part of the format contains a
      # cumulative elapsed-time token such as `[h]`, `[hh]`, `[m]` or `[s]`.
      def cumulative_duration?(format)
        active_text(format).match?(CUMULATIVE_UNIT)
      end

      # Quote- and escape-aware equivalent of
      # `Spreadsheet::Format#date_or_time?`, so time letters that only
      # appear inside quoted literals (for example the `[h]` in
      # `0"[h]"`) do not make the cell look like a date or time.
      def date_or_time?(format)
        active = active_text(format)
        !NUMBER_PLACEHOLDER.match?(active) && DATE_TIME_CODE.match?(active)
      end

      # Returns the format string with double-quoted literal regions and
      # backslash-escaped characters replaced by spaces, leaving only the
      # active format codes.
      def active_text(format)
        source = format.to_s
        active = String.new(capacity: source.length)
        index = 0
        quoted = false
        while index < source.length
          char = source[index]
          if quoted
            if char == '"'
              quoted = false
            end
            active << ' '
            index += 1
          elsif char == '"'
            quoted = true
            active << ' '
            index += 1
          elsif char == '\\' && index + 1 < source.length
            active << '  '
            index += 2
          else
            active << char
            index += 1
          end
        end
        active
      end
    end
  end
end
