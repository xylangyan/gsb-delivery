# frozen_string_literal: true

require "json"
require "time"

module RGeo
  module GeoJSON
    module Temporal
      module_function

      def coerce(value)
        case value
        when nil, Time
          value
        when String
          begin
            Time.iso8601(value)
          rescue ArgumentError
            Time.parse(value)
          end
        when respond_to?(:to_time)
          value.to_time
        else
          value
        end
      end
    end

    # A supplement that arrived after the survey directory was received. It
    # completes one of several possible original occurrences of the same
    # feature id. The supplement itself does not name an occurrence; its
    # candidate list does.
    class Supplement
      attr_reader :label, :id, :geometry, :candidates, :properties, :issued_at

      # +candidates+ accepts any of:
      #
      # [Integer]
      #   An occurrence number within this supplement's +id+.
      # [Array [id, number]]
      #   A fully qualified occurrence.
      # [Hash]
      #   Property constraints, for example <tt>{"crew" => "B"}</tt>, or an
      #   explicit <tt>{"occurrence" => 4}</tt>.
      # [Range, Proc]
      #   An occurrence range, or a predicate receiving the Feature.
      #
      # An empty candidate list means every fillable occurrence of this id.
      def initialize(label:, id:, geometry:, candidates: [], properties: nil, issued_at: nil)
        @label = label.to_s
        @id = id
        @geometry = geometry
        @candidates = Array(candidates).freeze
        @properties = normalize_properties(properties)
        @issued_at = Temporal.coerce(issued_at)
        @withdrawn_at = nil
      end

      # Build a supplement whose geometry is read from a GeoJSON geometry
      # object or string.
      def self.from_geojson(label:, id:, geometry:, candidates: [], properties: nil,
                            issued_at: nil, geo_factory: nil)
        factory = geo_factory || RGeo::Cartesian.preferred_factory
        parsed = if geometry.is_a?(RGeo::Feature::Instance)
                   geometry
                 else
                   Coder.new(geo_factory: factory).decode(geometry)
                 end
        new(label: label, id: id, geometry: parsed, candidates: candidates,
            properties: properties, issued_at: issued_at)
      end

      def withdrawn?
        !@withdrawn_at.nil?
      end

      def withdrawn_at
        @withdrawn_at
      end

      def issued_by?(time)
        return true if time.nil? || @issued_at.nil?

        @issued_at <= time
      end

      def withdrawn_by?(time)
        return false if @withdrawn_at.nil?

        time.nil? || @withdrawn_at <= time
      end

      def eligible_at?(time)
        issued_by?(time) && !withdrawn_by?(time)
      end

      def candidate_for?(occurrence)
        return false unless occurrence.id == @id
        return false if @properties && !match_properties?(occurrence.properties, @properties)
        return true if @candidates.empty?

        @candidates.any? { |candidate| candidate_matches?(candidate, occurrence) }
      end

      def same_geometry?(other)
        GeometryCompare.same?(geometry, other)
      end

      def inspect
        "#<#{self.class} label=#{@label.inspect} id=#{@id.inspect} issued_at=#{@issued_at.inspect}>"
      end

      private

      def normalize_properties(properties)
        return nil if properties.nil? || properties.empty?

        properties.each_with_object({}) { |(key, value), hash| hash[key.to_s] = value }
      end

      def candidate_matches?(candidate, occurrence)
        case candidate
        when Integer
          occurrence.number == candidate
        when Range
          candidate.include?(occurrence.number)
        when Array
          candidate.length == 2 && candidate[0] == occurrence.id && candidate[1] == occurrence.number
        when Hash
          explicit = candidate["occurrence"] || candidate[:occurrence]
          return occurrence.number == explicit if explicit

          match_properties?(occurrence.properties, normalize_properties(candidate))
        when Proc
          candidate.call(occurrence.feature)
        else
          false
        end
      end

      def match_properties?(actual, wanted)
        wanted.all? { |key, value| actual.key?(key) && actual[key] == value }
      end
    end

    # A sign-off sheet. The delivered count is interpreted over its survey
    # area (or id). Explicit delivered occurrences and confirmations pin the
    # attribution more tightly than a plain count.
    class SignOffSheet
      attr_reader :name, :issued_at, :area, :id, :delivered_count,
                  :delivered_occurrences, :confirmations

      def initialize(name:, issued_at:, area: nil, id: nil, delivered_count: nil,
                     delivered_occurrences: [], confirmations: {})
        @name = name.to_s
        @issued_at = Temporal.coerce(issued_at)
        @area = area
        @id = id
        @delivered_count = delivered_count
        @delivered_occurrences = Array(delivered_occurrences).freeze
        @confirmations = normalize_confirmations(confirmations)
      end

      def issued_by?(time)
        return true if time.nil? || @issued_at.nil?

        @issued_at <= time
      end

      def inspect
        "#<#{self.class} name=#{@name.inspect} issued_at=#{@issued_at.inspect}>"
      end

      private

      # Accept either a hash of occurrence key to confirmed geometry, or an
      # array of <tt>{"occurrence" => [id, number], "geometry" => ...}</tt>
      # entries, which is convenient for JSON manifests.
      def normalize_confirmations(confirmations)
        return {} if confirmations.nil?
        return confirmations unless confirmations.is_a?(Array)

        confirmations.each_with_object({}) do |entry, hash|
          next unless entry.is_a?(Hash)

          key = entry["occurrence"] || entry[:occurrence]
          hash[key] = entry["geometry"] || entry[:geometry]
        end
      end
    end

    # One actual feature occurrence in the survey directory. The occurrence
    # number is the 1-based position among the features sharing its id.
    class Occurrence
      attr_reader :id, :number, :feature

      def initialize(id, number, feature)
        @id = id
        @number = number
        @feature = feature
      end

      def geometry
        @feature.geometry
      end

      def geometry_state
        if @feature.respond_to?(:geometry_state)
          @feature.geometry_state
        else
          GeometryState.for_geometry(geometry)
        end
      end

      def properties
        @feature.properties
      end

      def fillable?
        geometry_state == GeometryState::ABSENT
      end

      def present?
        geometry_state == GeometryState::PRESENT
      end

      def key
        [@id, @number]
      end

      def inspect
        "#<#{self.class} id=#{@id.inspect} occurrence=#{@number} state=#{geometry_state}>"
      end
    end

    # Per-occurrence attribution in an archive report.
    class OccurrenceReport
      attr_reader :occurrence, :status, :possible_geometries

      def initialize(occurrence, status, possible_geometries, unfilled_possible, pinned_supplement)
        @occurrence = occurrence
        @status = status
        @possible_geometries = possible_geometries.freeze
        @unfilled_possible = unfilled_possible
        @pinned_supplement = pinned_supplement
      end

      def id
        @occurrence.id
      end

      def number
        @occurrence.number
      end

      def geometry_state
        @occurrence.geometry_state
      end

      def source_geometry
        @occurrence.geometry
      end

      def properties
        @occurrence.properties
      end

      def pinned_supplement
        @pinned_supplement
      end

      def determined?
        %i[present confirmed_null confirmed_empty determined].include?(@status)
      end

      def ambiguous?
        @status == :ambiguous
      end

      def unfilled?
        @status == :unfilled
      end

      def unfilled_possible?
        @unfilled_possible
      end

      # True when every remaining explanation yields the same geometry, or
      # when the source itself confirmed the geometry (or its absence).
      def geometry_determined?
        return true if determined?
        return false if @unfilled_possible

        geometries = @possible_geometries.map { |entry| entry[:geometry] }
        return true if geometries.empty?

        geometries.each_cons(2).all? { |left, right| GeometryCompare.same?(left, right) }
      end

      # Each possible geometry together with the supplement that would
      # supply it. +geometry+ is nil for leaving the occurrence pending.
      # These are alternatives: at most one may fill this occurrence in a
      # version, so they can only be submitted together as explanations.
      def interpretations
        list = @possible_geometries.map(&:dup)
        list << { supplement: nil, geometry: nil } if @unfilled_possible
        list
      end

      def inspect
        "#<#{self.class} id=#{id.inspect} occurrence=#{number} status=#{@status}>"
      end
    end

    # The result of solving one sign-off sheet against the supplements
    # eligible when it was issued.
    class SheetReport
      attr_reader :sheet, :possible_geometries, :pins, :conflicts, :matchings_count, :truncated

      def initialize(sheet, status:, possible_geometries:, pins:, conflicts:, matchings_count:, truncated:)
        @sheet = sheet
        @status = status
        @possible_geometries = possible_geometries
        @pins = pins
        @conflicts = conflicts.freeze
        @matchings_count = matchings_count
        @truncated = truncated
      end

      def valid?
        @status == :valid
      end

      def conflict?
        @status == :conflict
      end

      # A sheet that depended on a supplement withdrawn before this report
      # was taken. Earlier reports still show it as valid.
      def superseded?
        @status == :superseded
      end

      def inspect
        "#<#{self.class} sheet=#{@sheet.name.inspect} status=#{@status} conflicts=#{@conflicts.size}>"
      end
    end

    # The state of an Archive as of a particular time.
    class ArchiveReport
      attr_reader :at, :occurrences, :sheets, :conflicts, :truncated

      def initialize(at:, occurrences:, entries:, sheets:, conflicts:, truncated:)
        @at = at
        @occurrences = occurrences.freeze
        @entries = entries.freeze
        @sheets = sheets.freeze
        @conflicts = conflicts.freeze
        @truncated = truncated
      end

      def entries
        @entries
      end

      def determined
        entries.select(&:determined?)
      end

      def geometry_determined
        entries.select(&:geometry_determined?)
      end

      def ambiguous
        entries.select(&:ambiguous?)
      end

      def unfilled
        entries.select(&:unfilled?)
      end

      def conflicts?
        !@conflicts.empty?
      end

      def conflict_free?
        !conflicts?
      end

      def [](key)
        id, number = key
        entries.find { |entry| entry.id == id && entry.number == number }
      end

      def inspect
        "#<#{self.class} at=#{@at.inspect} occurrences=#{entries.size} conflicts=#{conflicts.size}>"
      end
    end

    # An append-only archive of raw survey occurrences, supplements, and
    # sign-off sheets. Reports are recomputed as of a time, so an explicit
    # withdrawal never rewrites what an earlier report observed.
    #
    # Coordinates, ordinary properties, and occurrence numbers are only ever
    # read through the stored RGeo Feature. A pending occurrence is never
    # completed from another feature that happens to share its id.
    class Archive
      MATCHING_LIMIT = 50_000

      attr_reader :geo_factory, :occurrences, :provenance

      def initialize(input = [], geo_factory: nil)
        @geo_factory = geo_factory || RGeo::Cartesian.preferred_factory
        @provenance = nil
        @occurrences = []
        @by_id = {}
        @supplements = {}
        @sheets = {}
        @events = []
        @sequence = 0
        import(input)
      end

      # Read a local sample package. The manifest names a directory file,
      # supplement files, and sign-off sheets, and carries their provenance.
      def self.load_package(path, geo_factory: nil)
        manifest = JSON.parse(File.read(File.join(path, "package.json")))
        archive = new(File.read(File.join(path, manifest.fetch("directory"))), geo_factory: geo_factory)
        archive.instance_variable_set(:@provenance, manifest["provenance"])

        manifest.fetch("supplements", []).each do |entry|
          geometry = JSON.parse(File.read(File.join(path, entry.fetch("geometry"))))
          supplement = Supplement.from_geojson(
            label: entry.fetch("label"),
            id: entry.fetch("id"),
            geometry: geometry,
            candidates: entry.fetch("candidates", []),
            issued_at: entry["issued_at"],
            geo_factory: archive.geo_factory
          )
          archive.add_supplement(supplement)
        end

        manifest.fetch("sheets", []).each do |entry|
          archive.add_sheet(SignOffSheet.new(
            name: entry.fetch("name"),
            issued_at: entry["issued_at"],
            area: entry["area"],
            id: entry["id"],
            delivered_count: entry["delivered_count"],
            delivered_occurrences: entry.fetch("delivered_occurrences", []),
            confirmations: entry.fetch("confirmations", {})
          ))
        end

        manifest.fetch("withdrawals", []).each do |entry|
          archive.withdraw_supplement(entry.fetch("label"), at: entry.fetch("at"))
        end

        archive
      end

      def import(input)
        counters = {}
        normalize_input(input).each do |feature|
          next unless feature.respond_to?(:geometry)

          id = feature_identity(feature)
          counters[id] = counters.fetch(id, 0) + 1
          number = feature.respond_to?(:occurrence) && feature.occurrence ? feature.occurrence : counters[id]
          add_occurrence(Occurrence.new(id, number, feature))
          counters[id] = number if number > counters[id]
        end
        self
      end

      def add_supplement(supplement, at: nil)
        label = supplement.label
        if @supplements.key?(label)
          raise ArgumentError, "supplement label #{label.inspect} is already archived"
        end

        @supplements[label] = supplement
        push_event(:supplement, at || supplement.issued_at, supplement)
        self
      end

      def add_sheet(sheet)
        @sheets[sheet.name] = sheet
        push_event(:sheet, sheet.issued_at, sheet)
        self
      end

      # Formally withdraw a supplement at +at+. Reports at or after that
      # time stop using it; earlier reports keep showing what was observed.
      def withdraw_supplement(label, at:)
        supplement = @supplements.fetch(label.to_s)
        supplement.instance_variable_set(:@withdrawn_at, Temporal.coerce(at))
        push_event(:withdrawal, supplement.withdrawn_at, supplement)
        self
      end

      def supplement(label)
        @supplements[label.to_s]
      end

      def supplements
        @supplements.values
      end

      def sheets
        @sheets.values
      end

      # Returns an ArchiveReport as of +time+. A nil time means now: all
      # archived material is eligible and withdrawals take effect.
      def report_at(time = nil)
        now = Temporal.coerce(time)
        ordered_sheets = @sheets.values.sort_by do |sheet|
          [sheet.issued_at.nil? ? 0 : 1, sheet.issued_at.nil? ? "" : sheet.issued_at.to_s, sheet.name]
        end

        pins = {}
        sheet_reports = []
        conflicts = []

        ordered_sheets.each do |sheet|
          next unless sheet.issued_by?(now)

          sheet_eligible = supplements.select { |supplement| supplement.eligible_at?(sheet.issued_at) }
          sheet_pins = pins.select do |label, _key|
            supplement = @supplements[label]
            supplement && sheet_eligible.include?(supplement)
          end

          matchings, truncated = solve(sheet, sheet_eligible, sheet_pins)

          if matchings.empty?
            if superseded_by_withdrawal?(sheet, sheet_pins, now)
              sheet_reports << SheetReport.new(
                sheet,
                status: :superseded,
                possible_geometries: possible_geometries(sheet_eligible, solve(nil, sheet_eligible, sheet_pins).first),
                pins: sheet_pins.dup,
                conflicts: [],
                matchings_count: 0,
                truncated: truncated
              )
            else
              conflict = conflict_for(sheet, sheet_pins, sheet_eligible)
              conflicts << conflict
              sheet_reports << SheetReport.new(
                sheet,
                status: :conflict,
                possible_geometries: possible_geometries(sheet_eligible, solve(nil, sheet_eligible, sheet_pins).first),
                pins: sheet_pins.dup,
                conflicts: [conflict],
                matchings_count: 0,
                truncated: truncated
              )
            end
          else
            assignments = possible_geometries(sheet_eligible, matchings)
            next_pins = sheet_pins.merge(determined_pins(assignments))
            sheet_reports << SheetReport.new(
              sheet,
              status: :valid,
              possible_geometries: assignments,
              pins: next_pins.dup,
              conflicts: [],
              matchings_count: matchings.size,
              truncated: truncated
            )
            pins = next_pins
          end
        end

        current_eligible = supplements.select { |supplement| supplement.eligible_at?(now) }
        current_pins = pins.select do |label, _key|
          supplement = @supplements[label]
          supplement && current_eligible.include?(supplement)
        end
        matchings, truncated = solve(nil, current_eligible, current_pins)
        assignments = possible_geometries(current_eligible, matchings)
        entries = build_entries(assignments, current_pins)
        ArchiveReport.new(
          at: now,
          occurrences: @occurrences.dup,
          entries: entries,
          sheets: sheet_reports,
          conflicts: conflicts,
          truncated: truncated
        )
      end

      def history
        @events.sort_by { |event| event_sort_key(event) }.map(&:dup)
      end

      private

      def normalize_input(input)
        return [] if input.nil?

        if input.is_a?(String) || input.is_a?(IO) ||
           (input.is_a?(Hash) && input.key?("type"))
          return decode_features(input)
        end

        if input.respond_to?(:each)
          items = input.to_a
          if items.any? { |item| item.is_a?(Hash) && item["type"] == "Feature" }
            return decode_features("type" => "FeatureCollection", "features" => items)
          end
          return items
        end

        [input]
      end

      def decode_features(input)
        coder = Coder.new(geo_factory: @geo_factory, geometry_state: true, occurrences: true)
        decoded = coder.decode(input)
        return [] if decoded.nil?

        decoded.is_a?(FeatureCollection) ? decoded.to_a : [decoded]
      end

      def feature_identity(feature)
        feature.respond_to?(:feature_id) ? feature.feature_id : feature.id
      end

      def add_occurrence(occurrence)
        @occurrences << occurrence
        (@by_id[occurrence.id] ||= []) << occurrence
      end

      def push_event(kind, at, object)
        @sequence += 1
        @events << { kind: kind, at: at, object: object, sequence: @sequence }
      end

      def event_sort_key(event)
        [event[:at].nil? ? 0 : 1, event[:at].nil? ? "" : event[:at].to_s, event[:sequence]]
      end

      def scoped_occurrences(sheet)
        return @occurrences if sheet.nil?

        selected = sheet.id ? @by_id.fetch(sheet.id, []) : @occurrences
        return selected if sheet.area.nil?

        selected.select { |occurrence| occurrence.properties["area"] == sheet.area }
      end

      def solve(sheet, supplements, pins)
        occurrences = scoped_occurrences(sheet).select(&:fillable?)
        candidates = {}
        occurrences.each do |occurrence|
          next unless occurrence.fillable?

          candidates[occurrence] = supplements.select { |supplement| supplement.candidate_for?(occurrence) }
        end

        used = {}
        pinned = {}
        pins.each do |label, key|
          occurrence = find_occurrence(key)
          supplement = @supplements[label]
          next unless occurrence && supplement
          next unless occurrence.fillable?
          next unless supplements.include?(supplement)
          next unless supplement.candidate_for?(occurrence)

          used[label] = true
          pinned[occurrence] = supplement
        end

        results = []
        truncated = false
        assignments = pinned.dup

        walker = lambda do |index|
          if results.size >= MATCHING_LIMIT
            truncated = true
            return
          end

          if index >= occurrences.length
            results << assignments.dup if sheet.nil? || sheet_satisfied?(sheet, assignments)
            return
          end

          occurrence = occurrences[index]
          if pinned.key?(occurrence)
            walker.call(index + 1)
          else
            walker.call(index + 1)

            candidates[occurrence].each do |supplement|
              next if used[supplement.label]

              assignments[occurrence] = supplement
              used[supplement.label] = true
              walker.call(index + 1)
              used.delete(supplement.label)
              assignments.delete(occurrence)
            end
          end
        end
        walker.call(0)
        [results, truncated]
      end

      def sheet_satisfied?(sheet, assignments)
        confirmations_satisfied?(sheet, assignments) &&
          required_occurrences_satisfied?(sheet, assignments) &&
          delivered_count_satisfied?(sheet, assignments)
      end

      def confirmations_satisfied?(sheet, assignments)
        sheet.confirmations.all? do |key, value|
          occurrence = occurrence_for_key(sheet, key)
          next false unless occurrence

          confirmation_satisfied?(occurrence, value, assignments)
        end
      end

      def confirmation_satisfied?(occurrence, value, assignments)
        if value == true
          return occurrence.present? || assignments.key?(occurrence)
        end

        if value.is_a?(String) && @supplements.key?(value)
          assigned = assignments[occurrence]
          return !assigned.nil? && assigned.label == value
        end

        wanted = coerce_geometry(value)
        return false unless wanted

        if occurrence.present?
          occurrence.geometry == wanted
        elsif occurrence.fillable?
          assigned = assignments[occurrence]
          !assigned.nil? && assigned.same_geometry?(wanted)
        else
          false
        end
      end

      def required_occurrences_satisfied?(sheet, assignments)
        sheet.delivered_occurrences.all? do |key|
          occurrence = occurrence_for_key(sheet, key)
          next false unless occurrence

          occurrence.present? || assignments.key?(occurrence)
        end
      end

      def delivered_count_satisfied?(sheet, assignments)
        return true if sheet.delivered_count.nil?

        occurrences = scoped_occurrences(sheet)
        delivered = occurrences.count { |occurrence| occurrence.present? || assignments.key?(occurrence) }
        delivered >= sheet.delivered_count
      end

      def occurrence_for_key(sheet, raw_key)
        if raw_key.is_a?(Array) && raw_key.length == 2
          find_occurrence(raw_key)
        elsif sheet.id
          @by_id.fetch(sheet.id, []).find { |occurrence| occurrence.number == raw_key }
        else
          matches = @occurrences.select { |candidate| candidate.number == raw_key }
          matches.first if matches.size == 1
        end
      end

      def find_occurrence(key)
        id, number = key
        @by_id.fetch(id, []).find { |occurrence| occurrence.number == number }
      end

      def coerce_geometry(value)
        return value if value.is_a?(RGeo::Feature::Instance)
        return nil if value.nil?

        if value.is_a?(Array)
          @geo_factory.point(*value.map(&:to_f))
        elsif value.is_a?(Hash)
          Coder.new(geo_factory: @geo_factory).decode(value)
        end
      end

      def possible_geometries(supplements, matchings)
        assignments = {}
        @occurrences.each do |occurrence|
          next unless occurrence.fillable?

          relevant = matchings.map { |matching| matching[occurrence] }
          labels = relevant.compact.map(&:label).uniq
          geometries = labels.each_with_object({}) do |label, hash|
            hash[label] = supplements.find { |supplement| supplement.label == label }
          end
          unfilled = relevant.any?(&:nil?)
          assignments[occurrence] = {
            labels: labels.sort,
            supplements: geometries,
            unfilled: unfilled
          }
        end
        assignments
      end

      def determined_pins(assignments)
        pins = {}
        assignments.each do |occurrence, possibility|
          next if possibility[:unfilled]
          next unless possibility[:labels].size == 1

          pins[possibility[:labels].first] = occurrence.key
        end
        pins
      end

      def build_entries(assignments, pins)
        @occurrences.map do |occurrence|
          if occurrence.fillable?
            possibility = assignments[occurrence] || { labels: [], supplements: {}, unfilled: true }
            pinned = pins_inverse(pins, occurrence)
            OccurrenceReport.new(
              occurrence,
              fillable_status(possibility),
              possibility[:supplements].map { |label, supplement| { supplement: label, geometry: supplement.geometry } },
              possibility[:unfilled],
              pinned
            )
          else
            status = case occurrence.geometry_state
                     when GeometryState::PRESENT then :present
                     when GeometryState::EMPTY then :confirmed_empty
                     else :confirmed_null
                     end
            OccurrenceReport.new(occurrence, status, [], false, nil)
          end
        end
      end

      def pins_inverse(pins, occurrence)
        pins.key(occurrence.key)
      end

      def fillable_status(possibility)
        labels = possibility[:labels]
        unfilled = possibility[:unfilled]
        return :unfilled if labels.empty? && unfilled
        return :determined if labels.size == 1 && !unfilled

        :ambiguous
      end

      def superseded_by_withdrawal?(sheet, pins, now)
        return false if now.nil?

        withdrawn = supplements.select do |supplement|
          supplement.withdrawn_at && supplement.withdrawn_at <= now &&
            supplement.issued_at && supplement.issued_at <= sheet.issued_at
        end
        return false if withdrawn.empty?

        scoped = scoped_occurrences(sheet)
        withdrawn.any? do |supplement|
          scoped.any? { |occurrence| occurrence.fillable? && supplement.candidate_for?(occurrence) } ||
            pins.values.any? { |key| find_occurrence(key)&.id == supplement.id } ||
            sheet.confirmations.values.any? { |value| value == supplement.label }
        end
      end

      def conflict_for(sheet, pins, supplements)
        pinned = pins.map { |label, key| "#{label}=>#{key.inspect}" }
        late = late_supplements(sheet, supplements)
        explained = late.empty? ? "" : "; #{late.map(&:label).join(', ')} arrived after this sheet was issued"
        {
          sheet: sheet.name,
          at: sheet.issued_at,
          message: "no supplement attribution satisfies #{sheet.name.inspect}" \
                   "#{pinned.empty? ? '' : " while keeping #{pinned.join(', ')}"}#{explained}",
          pins: pins,
          eligible_supplements: supplements.map(&:label),
          late_supplements: late.map(&:label)
        }
      end

      def late_supplements(sheet, supplements)
        supplements.select do |supplement|
          supplement.issued_at && sheet.issued_at && supplement.issued_at > sheet.issued_at
        end
      end
    end

    # Compares RGeo geometries conservatively across implementations.
    module GeometryCompare
      module_function

      def same?(left, right)
        return true if left.nil? && right.nil?
        return false if left.nil? || right.nil?
        return left == right if left.class == right.class

        left_text = left.respond_to?(:as_text) ? left.as_text : left.to_s
        right_text = right.respond_to?(:as_text) ? right.as_text : right.to_s
        left_text == right_text
      end
    end
  end
end
