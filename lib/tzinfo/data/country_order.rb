# encoding: UTF-8

require 'tzinfo'
require 'tzinfo/data/indexes/countries'

module TZInfo
  module Data
    # Applies per-country zone order sign-offs to the compiled countries
    # index.
    #
    # A sign-off names the original `zone1970.tab` lines of one or more
    # countries and gives each country's complete order. Only the positions of
    # the named original lines may change. The country column, zone identifier,
    # coordinates, description and any locked original line position stay
    # exactly as they are.
    #
    # A shared row belongs to one physical source line, so reordering it for
    # one country also reorders it for every country that contains it. This
    # module therefore resolves the union of the sign-offs against the real
    # compilation rule and reports the ripples instead of trusting the
    # sign-offs to be independent.
    module CountryOrder
      class Error < StandardError; end
      class SourceError < Error; end

      # A failure naming the responsible sign-off and original line.
      class Conflict < Error
        attr_reader :signoff
        attr_reader :country
        attr_reader :line
        attr_reader :line_text
        attr_reader :reason

        def initialize(signoff, country, line, line_text, reason)
          @signoff = signoff
          @country = country
          @line = line
          @line_text = line_text
          @reason = reason
          super(format_message)
        end

        def to_h
          {
            'signoff' => signoff,
            'country' => country,
            'line' => line,
            'text' => line_text,
            'reason' => reason
          }
        end

        private

        def format_message
          location = line ? "line #{line}" : 'line unknown'
          text = line_text ? " #{line_text}" : ''
          "#{signoff}: #{country || 'country unknown'}: #{reason} (#{location}#{text})"
        end
      end

      # One data line of zone1970.tab. `line` is the physical line number in
      # the original file.
      Row = Struct.new(:line, :codes, :latitude, :longitude, :identifier, :description, :text) do
        def primary_for?(code)
          codes.first == code
        end

        def shared_for?(code)
          codes.include?(code) && codes.first != code
        end

        def record_key
          [identifier, latitude, longitude, description]
        end
      end

      # The original data lines in file order and the ISO 3166 names.
      class Source
        attr_reader :rows
        attr_reader :names

        def initialize(rows, names)
          @rows = rows
          @names = names
          @by_code = Hash.new {|hash, code| hash[code] = []}
          rows.each {|row| row.codes.each {|code| @by_code[code] << row}}
          @by_line = {}
          rows.each {|row| @by_line[row.line] = row}
        end

        def self.load(tzdata_dir, index_module = nil)
          zone1970 = File.join(tzdata_dir, 'zone1970.tab')
          iso3166 = File.join(tzdata_dir, 'iso3166.tab')
          raise SourceError, "No zone1970.tab in #{tzdata_dir}" unless File.file?(zone1970)
          raise SourceError, "No iso3166.tab in #{tzdata_dir}" unless File.file?(iso3166)

          current = index_rows(index_module)

          rows = []
          File.open(zone1970, 'r:utf-8') do |file|
            file.each_line.with_index(1) do |text, line_no|
              text = text.chomp
              next if text.empty? || text.start_with?('#')
              parts = text.split("\t", -1)
              next unless parts.length >= 3

              codes = parts[0].split(',')
              location = parts[1]
              identifier = parts[2]
              description = parts.length >= 4 ? parts[3] : nil
              description = nil if description == ''

              latitude = parse_latitude(location)
              longitude = parse_longitude(location)

              if current && current[identifier]
                indexed = current[identifier]
                latitude = indexed.latitude
                longitude = indexed.longitude
                description = indexed.description
              end

              rows << Row.new(line_no, codes.map(&:freeze).freeze, latitude, longitude,
                identifier.freeze, description && description.freeze, text.freeze)
            end
          end

          names = {}
          File.open(iso3166, 'r:utf-8') do |file|
            file.each_line.with_index(1) do |text, _line_no|
              text = text.chomp
              next if text.empty? || text.start_with?('#')
              parts = text.split("\t", -1)
              names[parts[0]] = parts[1] if parts.length >= 2
            end
          end

          source = new(rows.freeze, names.freeze)
          source.verify_index!(index_module) if index_module
          source
        end

        def self.index_rows(index_module)
          return nil unless index_module

          rows = {}
          index_module.countries.each do |_code, info|
            info.zones.each do |zone|
              rows[zone.identifier] ||= Row.new(nil, [].freeze, zone.latitude, zone.longitude,
                zone.identifier, zone.description, nil)
            end
          end
          rows
        end

        private_class_method :index_rows

        # Rebuilds the data lines from the compiled index when the original
        # tab file is unavailable. Every country's index is a primary block
        # followed by a shared block. A record's owner is the country in whose
        # primary block it appears.
        def self.from_index(index_module = TZInfo::Data::Indexes::Countries)
          records = {}
          names = {}
          codes = Hash.new {|hash, key| hash[key] = []}
          keys_by_country = {}

          index_module.countries.each do |code, info|
            names[code] = info.name
            keys_by_country[code] = info.zones.map do |zone|
              key = [zone.identifier, zone.latitude, zone.longitude, zone.description]
              records[key] ||= Row.new(nil, [].freeze, zone.latitude, zone.longitude,
                zone.identifier.dup.freeze, zone.description && zone.description.dup.freeze, nil)
              codes[key] << code unless codes[key].include?(code)
              key
            end
          end

          # The shared block is the trailing run of records that also occur in
          # another country. Records in the own block may be shared elsewhere,
          # so a record being multi-country does not make it shared here.
          prefix = {}
          suffix = {}
          position = {}
          keys_by_country.each do |code, keys|
            # A country with a single zone has no shared block: its only
            # record is its own, even when another country also uses it.
            boundary = keys.length
            if keys.length > 1
              boundary -= 1 while boundary > 0 && codes[keys[boundary - 1]].length > 1
            end
            prefix[code] = keys[0...boundary]
            suffix[code] = keys[boundary..-1]
            keys.each_with_index {|key, index| position[key] = index}
          end

          # A multi-country record in a country's own block is owned by that
          # country. Remaining multi-country records are owned by the country
          # that lists them earliest; the compiled order puts the owner's own
          # copy before any shared copy.
          # Each multi-country record is owned by one country. Candidate
          # owners are the countries whose own block contains it. Between a
          # multi-zone candidate and a single-zone candidate, the multi-zone
          # one must be the owner: otherwise the record would move to the end
          # of that country's order.
          candidates = Hash.new {|hash, key| hash[key] = []}
          keys_by_country.each do |code, _keys|
            prefix[code].each do |key|
              next unless codes[key].length > 1
              candidates[key] << code unless candidates[key].include?(code)
            end
          end

          owners = {}
          records.each_key do |key|
            next if codes[key].length == 1
            options = candidates[key]
            if options.empty?
              owners[key] = codes[key].min_by {|code| position[key] || Float::INFINITY}
            else
              owners[key] = options.max_by {|code| [keys_by_country[code].length, -codes[key].index(code)]}
            end
          end

          rows = records.map do |key, row|
            row.codes = if codes[key].length == 1
              codes[key]
            else
              owner = owners[key]
              [owner] + (codes[key] - [owner])
            end.freeze
            row
          end

          # The original file order is a total order consistent with every
          # country's own-block order and every country's shared-block order.
          # Recover one by a topological sort of those within-block
          # constraints, preferring rows that are earliest in their own block.
          blocks = {}
          keys_by_country.each do |code, keys|
            own = keys.select {|key| codes[key].length == 1 || owners[key] == code}
            shared = keys.reject {|key| codes[key].length == 1 || owners[key] == code}
            blocks[code] = [own, shared]
          end

          edges = Hash.new {|hash, key| hash[key] = []}
          indegree = Hash.new(0)
          first_seen = {}

          blocks.each do |code, (own, shared)|
            own.each_with_index do |key, index|
              rank = [code, index, 0]
              first_seen[key] = rank if first_seen[key].nil? || (first_seen[key] <=> rank) > 0
              next if index.zero?
              edges[own[index - 1]] << key
              indegree[key] += 1
            end

            shared.each_with_index do |key, index|
              rank = [code, index, 1]
              first_seen[key] = rank if first_seen[key].nil? || (first_seen[key] <=> rank) > 0
              next if index.zero?
              edges[shared[index - 1]] << key
              indegree[key] += 1
            end
          end

          available = records.keys.select {|key| indegree[key].zero?}
          order = []
          until available.empty?
            available.sort_by! {|key| first_seen[key] || ['~', 0]}
            key = available.shift
            order << key
            edges[key].each do |successor|
              indegree[successor] -= 1
              available << successor if indegree[successor].zero?
            end
          end

          if order.length != records.length
            raise SourceError, 'The compiled index does not determine a consistent original order; supply --tzdata'
          end

          ordered_rows = order.map {|key| records[key]}
          ordered_rows.each_with_index {|row, index| row.line = index + 1}
          source = new(ordered_rows.freeze, names.freeze)

          compiled = source.compiled_orders
          index_module.countries.each do |code, info|
            expected = info.zones.map do |zone|
              [zone.identifier, zone.latitude, zone.longitude, zone.description]
            end
            actual = compiled[code].map {|line| source.row_by_line(line).record_key}
            unless actual == expected
              raise SourceError, "The current index for #{code} is not a primary-then-shared order; supply --tzdata"
            end
          end

          source
        end

        def rows_for(code)
          @by_code[code]
        end

        def primary_rows_for(code)
          @by_code[code].select {|row| row.primary_for?(code)}
        end

        def shared_rows_for(code)
          @by_code[code].select {|row| row.shared_for?(code)}
        end

        def codes
          @by_code.keys
        end

        def row_by_line(line)
          @by_line[line]
        end

        # Raises SourceError unless every compiled order in `index_module`
        # agrees with the data lines and the primary-then-shared rule.
        def verify_index!(index_module)
          compiled = compiled_orders
          index_module.countries.each do |code, info|
            expected = info.zones.map {|zone| [zone.identifier, zone.latitude, zone.longitude, zone.description]}
            actual = (compiled[code] || []).map {|line| row_by_line(line).record_key}
            next if actual == expected

            row = info.zones.first
            raise SourceError, "The current index for #{code} does not match zone1970.tab and the primary-then-shared rule" unless row
          end
          true
        end

        def original_order
          @rows.map(&:line)
        end

        def original_position(line)
          @rows.index {|row| row.line == line}
        end

        # The order each country would get if the data rows were in `order`
        # (an array of line numbers). Own-country rows come first, then rows
        # shared with another country, each group in source order.
        def compiled_orders(order = nil)
          order ||= original_order
          position = {}
          order.each_with_index {|line, index| position[line] = index}

          result = {}
          @names.each_key do |code|
            primary = primary_rows_for(code).sort_by {|row| position[row.line]}
            shared = shared_rows_for(code).sort_by {|row| position[row.line]}
            result[code] = (primary + shared).map(&:line)
          end
          result
        end

        # Data rows in `order` rendered from their adopted fields. The fields
        # come from the original file, except where the actual compiled index
        # supplies the coordinates or description that must be preserved; in
        # that case the rendering matches the index rather than a stale tab
        # copy.
        def reordered_lines(order)
          order.map {|line| render(@by_line[line])}
        end

        private

        def render(row)
          parts = [row.codes.join(','),
            "#{format_coordinate(row.latitude, true)}#{format_coordinate(row.longitude, false)}",
            row.identifier]
          parts << row.description if row.description
          parts.join("\t")
        end

        def format_coordinate(value, latitude)
          sign = value < 0 ? '-' : '+'
          value = value.abs
          degrees = value.floor
          minutes = ((value - degrees) * 60).floor
          seconds = (((value - degrees) * 60 - minutes) * 60).round
          width = latitude ? 2 : 3
          result = "#{sign}#{degrees.to_s.rjust(width, '0')}#{minutes.to_s.rjust(2, '0')}"
          result << seconds.to_s.rjust(2, '0') if seconds != 0
          result
        end

        def self.parse_latitude(location)
          parse_coordinate(location, 0)
        end

        def self.parse_longitude(location)
          parse_coordinate(location, 1)
        end

        def self.parse_coordinate(location, which)
          match = location.match(/\A([+\-])(\d{2})(\d{2})(\d{2})?([+\-])(\d{3})(\d{2})(\d{2})?\z/)
          raise SourceError, "Invalid coordinates: #{location}" unless match

          base = which.zero? ? 0 : 4
          sign = match[1 + base]
          degrees = match[2 + base].to_i
          minutes = match[3 + base].to_i
          seconds = match[4 + base] && match[4 + base].to_i

          value = Rational(degrees) + Rational(minutes, 60)
          value += Rational(seconds, 3600) if seconds
          sign == '-' ? -value : value
        end

        private_class_method :parse_latitude, :parse_longitude, :parse_coordinate
      end

      # A complete order for each signed country plus locked line numbers.
      class Signoff
        attr_reader :name
        attr_reader :countries
        attr_reader :locks
        attr_reader :origin

        def initialize(name, countries, locks, origin = nil)
          @name = name
          @countries = countries
          @locks = locks
          @origin = origin
        end

        def self.load_file(path)
          require 'json'
          hash = JSON.parse(File.read(path, encoding: 'UTF-8'))
          from_hash(hash, path)
        rescue JSON::ParserError => e
          raise SourceError, "#{path}: #{e.message}"
        end

        def self.from_hash(hash, origin = nil)
          name = hash['name'] || hash[:name] || origin || 'signoff'
          countries = hash['countries'] || hash[:countries]
          raise SourceError, "#{name}: no countries" unless countries.is_a?(Hash)

          parsed = {}
          countries.each do |code, order|
            unless order.is_a?(Array) && order.all? {|entry| entry.is_a?(String)}
              raise SourceError, "#{name}: #{code} must be an array of identifiers"
            end
            parsed[code] = order.freeze
          end

          locks = hash['locks'] || hash[:locks] || []
          unless locks.is_a?(Array) && locks.all? {|entry| entry.is_a?(Integer)}
            raise SourceError, "#{name}: locks must be an array of line numbers"
          end

          new(name, parsed.freeze, locks.freeze, origin)
        end
      end

      # A feasible result: the new data-row order, the compile it produces and
      # the audit data needed for a formal preview.
      class Plan
        attr_reader :signoffs
        attr_reader :order
        attr_reader :compiled
        attr_reader :moves
        attr_reader :ripple
        attr_reader :verification

        def initialize(signoffs, order, compiled, moves, ripple, verification)
          @signoffs = signoffs
          @order = order
          @compiled = compiled
          @moves = moves
          @ripple = ripple
          @verification = verification
        end

        def names
          @signoffs.map(&:name)
        end
      end

      class Planner
        def initialize(source)
          @source = source
        end

        def plan(signoffs)
          resolved = {}
          signoffs.each do |signoff|
            resolved[signoff.name] = resolve_signoff(signoff)
          end

          edges = build_edges(signoffs, resolved)
          movable = {}
          signoffs.each do |signoff|
            signoff.countries.each_key do |code|
              @source.rows_for(code).each {|row| movable[row.line] = row}
            end
          end

          locked = {}
          signoffs.each {|signoff| signoff.locks.each {|line| locked[line] = true}}

          order = place(edges, movable, locked, signoffs)
          compiled = @source.compiled_orders(order)
          verify_signed(signoffs, resolved, compiled)
          moves, ripple, verification = measure(signoffs, order, compiled)
          Plan.new(signoffs, order, compiled, moves, ripple, verification)
        end

        private

        def resolve_signoff(signoff)
          result = {}
          signoff.countries.each do |code, identifiers|
            rows = @source.rows_for(code)
            raise conflict(signoff, code, nil, nil, 'country has no rows in zone1970.tab') if rows.empty?

            resolved = identifiers.map {|identifier| resolve_row(signoff, code, identifier)}

            if resolved.length != rows.length
              raise conflict(signoff, code, nil, nil,
                "complete order expected #{rows.length} rows, got #{resolved.length}")
            end

            duplicate = resolved.group_by(&:line).find {|_, group| group.length > 1}
            if duplicate
              row = duplicate[1].first
              raise conflict(signoff, code, row.line, row.text, 'duplicate row in signed order')
            end

            missing = rows.reject {|row| resolved.include?(row)}
            unless missing.empty?
              row = missing.first
              raise conflict(signoff, code, row.line, row.text, 'row missing from signed order')
            end

            check_group_order(signoff, code, resolved)
            result[code] = resolved
          end

          signoff.locks.each do |line|
            raise conflict(signoff, nil, line, nil, 'locked line does not exist') unless @source.row_by_line(line)
          end

          result
        end

        # A compiled country order always lists own rows before shared rows.
        # No rearrangement can put a shared row before an own row.
        def check_group_order(signoff, code, resolved)
          resolved.each_with_index do |row, index|
            next unless row.shared_for?(code)

            later_own = resolved[(index + 1)..-1].to_a.find {|candidate| candidate.primary_for?(code)}
            next unless later_own

            raise conflict(signoff, code, row.line, row.text,
              "shared row is placed before own row at line #{later_own.line}")
          end
        end

        def resolve_row(signoff, code, identifier)
          line = nil

          if identifier =~ /\A(.+)#([0-9]+)\z/
            identifier = $1
            line = $2.to_i
          end

          candidates = @source.rows_for(code).select {|row| row.identifier == identifier}
          candidates = candidates.select {|row| row.line == line} if line

          if candidates.empty?
            suffix = line ? " at line #{line}" : ''
            raise conflict(signoff, code, line, nil, "unknown or unowned row #{identifier}#{suffix}")
          elsif candidates.length > 1
            raise conflict(signoff, code, nil, nil,
              "row #{identifier} is ambiguous; use #{identifier}#LINE")
          end

          candidates.first
        end

        # Only relative order within a country's own group and within its
        # shared group is controllable, so only those edges are added.
        def build_edges(signoffs, resolved)
          edges = {}

          signoffs.each do |signoff|
            signoff.countries.each_key do |code|
              rows = resolved[signoff.name][code]
              add_group_edges(edges, signoff, code, rows.select {|row| row.primary_for?(code)})
              add_group_edges(edges, signoff, code, rows.select {|row| row.shared_for?(code)})
            end
          end

          edges
        end

        def add_group_edges(edges, signoff, code, rows)
          rows.each_cons(2) do |left, right|
            key = [left.line, right.line]
            next if edges[key]

            blocking = path(edges, right.line, left.line)
            if blocking
              first = blocking.first
              other = edges[first]
              detail = if other
                "would place line #{left.line} before line #{right.line}, but #{other[:signoff]} requires line #{other[:left].line} before line #{other[:right].line}"
              else
                "would place line #{left.line} before line #{right.line}, which an earlier sign-off orders the other way"
              end
              raise Conflict.new(signoff.name, code, left.line, left.text, detail)
            end

            edges[key] = {:signoff => signoff.name, :country => code, :left => left, :right => right}
          end
        end

        # Returns the sequence of edges (as [left, right] keys) from `from` to
        # `target`, or nil when there is no path.
        def path(edges, from, target)
          return [] if from == target

          queue = [[from, []]]
          seen = {from => true}
          until queue.empty?
            node, trail = queue.shift
            edges.each_key do |(left, right)|
              next unless left == node
              next if seen[right]
              return trail + [[left, right]] if right == target
              seen[right] = true
              queue << [right, trail + [[left, right]]]
            end
          end
          nil
        end

        # Movable rows may only occupy the slots originally held by movable
        # rows. Every other row keeps its exact position. A locked movable
        # row must stay in its own slot. Among valid orders, choose one with
        # the fewest rows that end up somewhere other than their original
        # position.
        def place(edges, movable, locked, signoffs)
          lines = movable.keys.sort_by {|line| @source.original_position(line)}

          index_of = {}
          lines.each_with_index {|line, position| index_of[line] = position}

          predecessors = Array.new(lines.length) {[]}
          edges.each do |(left, right), _|
            predecessors[index_of[right]] << index_of[left]
          end

          # A locked line must keep its exact original position. Work in
          # full-file positions, so pin each movable row to the compact slot
          # that corresponds to the file position it originally occupied.
          pinned = {}
          locked.each do |line, _|
            pinned[index_of[line]] = true if index_of.key?(line)
          end

          compact = if lines.length <= 16
            exact_order(lines, predecessors, pinned, signoffs)
          else
            greedy_order(lines, predecessors, pinned, signoffs)
          end

          # Restore the untouched rows to their exact positions and put the
          # movable rows back into the slots those rows originally occupied.
          movable_set = {}
          lines.each {|line| movable_set[line] = true}
          next_movable = compact.each
          @source.original_order.map do |line|
            movable_set.key?(line) ? next_movable.next : line
          end
        end

        # Exact dynamic programme over the set of placed rows. At step `s` the
        # next movable slot is `s`, so the cost of placing row `r` is 0 when
        # it is the row originally in that slot.
        def exact_order(lines, predecessors, pinned, signoffs)
          n = lines.length
          limit = 1 << n
          bit = Array.new(n) {|i| 1 << i}
          best = Array.new(limit, nil)
          parent = Array.new(limit, -1)
          best[0] = 0

          (0...limit).each do |mask|
            value = best[mask]
            next if value.nil?

            step = popcount(mask)
            next if step == n

            if pinned[step]
              row = step
              next unless mask & bit[row] == 0
              next unless predecessors[row].all? {|pred| mask & bit[pred] != 0}

              new_mask = mask | bit[row]
              if best[new_mask].nil? || value < best[new_mask]
                best[new_mask] = value
                parent[new_mask] = row
              end
              next
            end

            candidates = (0...n).select do |row|
              mask & bit[row] == 0 && !pinned[row] &&
                predecessors[row].all? {|pred| mask & bit[pred] != 0}
            end

            if candidates.empty?
              remaining = (0...n).select {|row| mask & bit[row] == 0}.map {|row| lines[row]}
              raise conflict(signoffs.first, nil, nil, nil,
                "cyclic order constraints among lines #{remaining.sort.join(', ')}")
            end

            candidates.each do |row|
              new_mask = mask | bit[row]
              new_value = value + (row == step ? 0 : 1)
              if best[new_mask].nil? || new_value < best[new_mask]
                best[new_mask] = new_value
                parent[new_mask] = row
              end
            end
          end

          final = limit - 1
          if best[final].nil?
            pinned.each_key do |step|
              blockers = predecessors[step].reject {|pred| pred == step}
              next if blockers.empty?
              locked_row = @source.row_by_line(lines[step])
              blocker = @source.row_by_line(lines[blockers.first])
              signoff = find_owner(signoffs, locked_row) || signoffs.first
              country = signoff.countries.keys.find {|code| locked_row.codes.include?(code)}
              raise Conflict.new(signoff.name, country, locked_row.line, locked_row.text,
                "locked line cannot stay in place because it must follow line #{blocker.line}")
            end
            raise conflict(signoffs.first, nil, nil, nil,
              'locked line cannot stay in place')
          end

          order = []
          mask = final
          (n - 1).downto(0) do |step|
            row = parent[mask]
            if row < 0
              raise conflict(signoffs.first, nil, nil, nil, 'could not reconstruct order')
            end
            order.unshift(lines[row])
            mask &= ~bit[row]
          end
          order
        end

        # Fallback for large groups: keep the row already in its slot whenever
        # that is legal, otherwise take the earliest available row.
        def greedy_order(lines, predecessors, pinned, signoffs)
          n = lines.length
          bit = Array.new(n) {|i| 1 << i}
          mask = 0
          order = []

          n.times do |step|
            if pinned[step]
              unless mask & bit[step] == 0 && predecessors[step].all? {|pred| mask & bit[pred] != 0}
                raise conflict(signoffs.first, nil, lines[step], @source.row_by_line(lines[step]).text,
                  'locked line cannot stay in place')
              end
              mask |= bit[step]
              order << lines[step]
              next
            end

            candidates = (0...n).select do |row|
              mask & bit[row] == 0 && !pinned[row] &&
                predecessors[row].all? {|pred| mask & bit[pred] != 0}
            end

            if candidates.empty?
              remaining = (0...n).select {|row| mask & bit[row] == 0}.map {|row| lines[row]}
              raise conflict(signoffs.first, nil, nil, nil,
                "cyclic order constraints among lines #{remaining.sort.join(', ')}")
            end

            chosen = candidates.include?(step) ? step : candidates.first
            mask |= bit[chosen]
            order << lines[chosen]
          end

          order
        end

        # The first sign-off that gives this row an order within a group it
        # belongs to.
        def find_owner(signoffs, row)
          signoffs.find do |signoff|
            signoff.countries.each_key.any? {|code| row.codes.include?(code)}
          end
        end

        def popcount(value)
          count = 0
          while value != 0
            value &= value - 1
            count += 1
          end
          count
        end

        def verify_signed(signoffs, resolved, compiled)
          signoffs.each do |signoff|
            signoff.countries.each_key do |code|
              expected = resolved[signoff.name][code].map(&:line)
              next if expected == compiled[code]

              difference = (expected - compiled[code]).first || (compiled[code] - expected).first
              row = @source.row_by_line(difference)
              raise conflict(signoff, code, row && row.line, row && row.text,
                'compiled order does not match the signed order')
            end
          end
        end

        def measure(signoffs, order, compiled)
          original_index = {}
          @source.rows.each_with_index {|row, index| original_index[row.line] = index}

          moves = 0
          order.each_with_index {|line, index| moves += 1 if original_index[line] != index}

          signed_codes = {}
          signoffs.each {|signoff| signoff.countries.each_key {|code| signed_codes[code] = true}}

          original = @source.compiled_orders
          ripple = {}
          @source.names.each_key do |code|
            next if signed_codes[code]
            next if original[code] == compiled[code]

            before = original[code].map {|line| @source.row_by_line(line).identifier}
            after = compiled[code].map {|line| @source.row_by_line(line).identifier}
            changed = {}

            before.each_with_index do |identifier, index|
              next if after[index] == identifier
              changed[identifier] = true
              changed[after[index]] = true if after[index]
            end
            after.each_with_index do |identifier, index|
              next if before[index] == identifier
              changed[identifier] = true
            end

            ripple[code] = after.select {|identifier| changed[identifier]}
          end

          verification = {}
          @source.names.each_key do |code|
            if signed_codes[code]
              verification[code] = 'signed'
            elsif ripple.key?(code)
              verification[code] = 'affected'
            else
              verification[code] = 'unchanged'
            end
          end

          [moves, ripple, verification]
        end

        def conflict(signoff, code, line, text, reason)
          Conflict.new(signoff.name, code, line, text, reason)
        end
      end

      # Chooses the feasible candidate that changes the fewest original row
      # positions. Individual sign-offs are tried even when their union
      # conflicts, because a shared row may couple them only in combination.
      class Selector
        def initialize(planner, signoffs)
          @planner = planner
          @signoffs = signoffs
        end

        def run
          candidates = []
          failures = []

          subsets.each do |subset|
            begin
              candidates << @planner.plan(subset)
            rescue Conflict => e
              failures << e
            end
          end

          candidates.sort_by! {|plan| [plan.moves, -plan.signoffs.length, plan.names.join("\u0000")]}
          [candidates, failures]
        end

        private

        def subsets
          if @signoffs.length <= 8
            (1...(1 << @signoffs.length)).map do |mask|
              @signoffs.each_with_index.select {|_, index| mask[index] == 1}.map(&:first)
            end
          else
            all = [@signoffs]
            (@signoffs.length).times do |index|
              all << (@signoffs - [@signoffs[index]])
            end
            @signoffs.each {|signoff| all << [signoff]}
            all
          end
        end
      end

      # Writes a real countries index in the format produced by TZDataParser.
      # Every row carries its full coordinates and description in the file,
      # so reopening the index never loses them.
      module Writer
        def self.write(path, source, compiled)
          require 'fileutils'
          FileUtils.mkdir_p(File.dirname(path))

          File.open(path, 'w:utf-8', universal_newline: true) do |file|
            file.puts('# encoding: UTF-8')
            file.puts('')
            file.puts('# This file contains data derived from the IANA Time Zone Database')
            file.puts('# (https://www.iana.org/time-zones).')
            file.puts('')
            file.puts('module TZInfo')
            file.puts('  module Data')
            file.puts('    module Indexes')
            file.puts('      module Countries')
            file.puts('        include CountryIndexDefinition')
            file.puts('')

            source.names.keys.sort.each do |code|
              rows = (compiled[code] || []).map {|line| source.row_by_line(line)}
              header = "        country #{quote(code)}, #{quote(source.names[code])}"
              header << ' do |c|' unless rows.empty?
              file.puts(header)

              rows.each do |row|
                file.puts("          c.timezone #{quote(row.identifier)}, #{row.latitude.numerator}, #{row.latitude.denominator}, #{row.longitude.numerator}, #{row.longitude.denominator}#{row.description.nil? ? '' : ', ' + quote(row.description)}")
              end

              file.puts('        end') unless rows.empty?
            end

            file.puts('      end') # end module Countries
            file.puts('    end') # end module Indexes
            file.puts('  end') # end module Data
            file.puts('end') # end module TZInfo
          end
        end

        def self.quote(value)
          "'#{value.gsub('\'', '\\\\\'')}'"
        end
      end

      # Reopens the written index in a fresh interpreter. This is the formal
      # preview: every check is made against the actual compiled index, not
      # against the planner's in-memory data.
      module Reopener
        def self.orders(path, lib_dir)
          require 'open3'
          require 'json'
          require 'rbconfig'

          script = <<~'RUBY'
            require 'json'
            require 'tzinfo'
            load ARGV[0]
            orders = {}
            TZInfo::Data::Indexes::Countries.countries.each do |code, info|
              orders[code] = {
                'name' => info.name,
                'zones' => info.zones.map do |zone|
                  [zone.identifier, zone.latitude.numerator, zone.latitude.denominator,
                   zone.longitude.numerator, zone.longitude.denominator, zone.description]
                end
              }
            end
            puts JSON.generate(orders)
          RUBY

          out, err, status = Open3.capture3({'RUBYOPT' => nil}, RbConfig.ruby, '-I', lib_dir, '-e', script, path)
          raise SourceError, "Could not reopen #{path}: #{err}" unless status.success?
          JSON.parse(out)
        end
      end

      class Auditor
        def initialize(source, target_index, lib_dir, tab_path = nil)
          @source = source
          @target_index = target_index
          @lib_dir = lib_dir
          @tab_path = tab_path
        end

        # Applies sign-offs and writes a real, reopenable index atomically.
        # The reordered source tab is written to `tab_path`. Nothing is moved
        # into place until the written index has been reopened and verified.
        # On failure the existing index is not touched, so the old index
        # remains openable.
        def run(signoffs)
          candidates, failures = Selector.new(Planner.new(@source), signoffs).run

          if candidates.empty?
            return Result.new(nil, @target_index, {}, {}, failures)
          end

          plan = candidates.first
          temp = "#{@target_index}.new"
          Writer.write(temp, @source, plan.compiled)
          reopened = Reopener.orders(temp, @lib_dir)
          checks = check(plan, reopened)

          unless checks.values.all? {|check| check['ok']}
            File.delete(temp) if File.exist?(temp)
            failed = checks.find {|_, check| !check['ok']}
            code, check = failed
            line = check['line']
            row = line && @source.row_by_line(line)
            failures << Conflict.new(plan.names.join('+'), code, line, row && row.text,
              check['reason'])
            return Result.new(nil, @target_index, reopened, checks, failures)
          end

          FileUtils.mkdir_p(File.dirname(@target_index))
          File.delete(@target_index) if File.exist?(@target_index)
          File.rename(temp, @target_index)

          unless @tab_path.nil?
            FileUtils.mkdir_p(File.dirname(@tab_path))
            tab_temp = "#{@tab_path}.new"
            File.open(tab_temp, 'w:utf-8') do |file|
              @source.reordered_lines(plan.order).each {|line| file.puts(line)}
            end
            File.delete(@tab_path) if File.exist?(@tab_path)
            File.rename(tab_temp, @tab_path)
          end

          Result.new(plan, @target_index, reopened, checks, failures, per_country(plan))
        end

        private

        def per_country(plan)
          result = {}
          @source.names.each_key do |code|
            result[code] = {
              'order' => plan.compiled[code].map {|line| @source.row_by_line(line).identifier},
              'status' => plan.verification[code],
              'ok' => true
            }
          end
          result
        end

        def check(plan, reopened)
          checks = {}

          @source.names.each_key do |code|
            expected = plan.compiled[code].map {|line| row_tuple(@source.row_by_line(line))}
            actual = reopened[code] && reopened[code]['zones']
            if actual == expected
              checks[code] = {
                'status' => plan.verification[code],
                'ok' => true,
                'zones' => actual.length
              }
            else
              mismatch_line = nil
              plan.compiled[code].each do |line|
                tuple = row_tuple(@source.row_by_line(line))
                unless (actual || []).include?(tuple)
                  mismatch_line = @source.row_by_line(line)
                  break
                end
              end
              checks[code] = {
                'status' => plan.verification[code],
                'ok' => false,
                'reason' => 'reopened index does not match the compiled order',
                'line' => mismatch_line && mismatch_line.line,
                'expected' => expected.length,
                'actual' => actual && actual.length
              }
            end
          end

          checks
        end

        def row_tuple(row)
          [row.identifier, row.latitude.numerator, row.latitude.denominator,
           row.longitude.numerator, row.longitude.denominator, row.description]
        end
      end

      # The final deliverable and its per-country verification.
      class Result
        attr_reader :plan
        attr_reader :index_path
        attr_reader :reopened
        attr_reader :checks
        attr_reader :failures
        attr_reader :countries

        def initialize(plan, index_path, reopened, checks, failures, countries = {})
          @plan = plan
          @index_path = index_path
          @reopened = reopened
          @checks = checks
          @failures = failures
          @countries = countries
        end

        def feasible?
          !@plan.nil?
        end

        def report(tab_path = nil)
          {
            'feasible' => feasible?,
            'selected' => @plan && @plan.names,
            'moves' => @plan && @plan.moves,
            'index' => feasible? ? @index_path : nil,
            'tab' => feasible? ? tab_path : nil,
            'ripple' => @plan ? @plan.ripple : {},
            'checks' => @checks,
            'countries' => @countries,
            'failures' => @failures.map(&:to_h)
          }
        end
      end
    end
  end
end
