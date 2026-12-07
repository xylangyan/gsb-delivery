# frozen_string_literal: true

module Dispatch
  # Mirrors the candidate generation of the frozen
  # +ZipKit::UniquifyFilename+ algorithm so the planner can reason about
  # probe chains and compress long numbering families without sealing a ZIP
  # for every ordering.
  #
  # The real write port still performs the authoritative rename via
  # +ZipKit::UniquifyFilename+; the differential tests lock this mirror to
  # the shipped implementation across randomized occupancy states.
  module NameFamily
    COPY_PATTERN = /\((\d+)\)$/
    DOUBLE_EXT_PATTERN = /gz|zip/

    # Split a wire path exactly like ZipKit::UniquifyFilename: the last two
    # dot parts are treated as one extension when the final part looks like
    # +gz+/+zip+ (so +plan.tar.gz+ keeps +.tar.gz+ together).
    #
    # @return [Array(Array<String>, Object, String)] prefix dot-parts, raw
    #   extension (String, Array of two Strings or nil), stem
    def self.split_path(path)
      parts = path.split(".")
      ext = if parts.last =~ DOUBLE_EXT_PATTERN && parts.size > 2
              parts.pop(2)
            elsif parts.size > 1
              parts.pop
            end
      stem = parts.pop.to_s
      [parts, ext, stem]
    end

    def self.build_candidate(prefix_parts, ext, stem)
      (prefix_parts + [stem, ext]).compact.join(".")
    end

    # The ordered probe chain the real renamer walks for `path`. The chain
    # ends with the first candidate the occupancy predicate considers free
    # (that candidate is the actual hit). When the requested path itself is
    # free the chain is a single entry with +renamed: false+.
    #
    # @param occupied [#call] receives a candidate path, returns true if used
    # @return [Array<Hash>] probes with :candidate, :counter and :occupied
    def self.probe_chain(path, occupied)
      return [{ candidate: path, counter: nil, occupied: false, renamed: false }] unless occupied.call(path)

      prefix_parts, ext, original_stem = split_path(path)
      chain = []
      counter = 1
      loop do
        new_stem = if original_stem.match?(COPY_PATTERN)
                     original_stem.sub(COPY_PATTERN, "(#{counter})")
                   else
                     "#{original_stem} (#{counter})"
                   end
        candidate = build_candidate(prefix_parts, ext, new_stem)
        is_occupied = occupied.call(candidate)
        chain << { candidate: candidate, counter: counter, occupied: is_occupied, renamed: true }
        break unless is_occupied

        counter += 1
      end
      chain
    end

    # Family signature of a candidate path: the dot-prefix/extension group
    # with any trailing +(n)+ counter (and the space before it) removed from
    # the stem. Paths that differ only by the generated counter - including
    # a literal pre-existing counter - share a family.
    def self.family_key(path)
      prefix_parts, ext, stem = split_path(path)
      canonical_stem = stem.sub(/\s*\(\d+\)$/, "")
      [prefix_parts, ext, canonical_stem]
    end

    # The canonical base path of a family (the unnumbered requested name).
    def self.base_path_for(key)
      prefix_parts, ext, canonical_stem = key
      build_candidate(prefix_parts, ext, canonical_stem)
    end

    # Extract the trailing counter of a stem, if any. The unnumbered base
    # name is counter 0.
    def self.trailing_counter(path)
      _prefix, _ext, stem = split_path(path)
      match = stem.match(COPY_PATTERN)
      match ? match[1].to_i : 0
    end
  end

  # Compresses the occupied paths of one naming family into consecutive
  # number segments. For a family such as +plan.tar.gz+ the occupied paths
  # +plan.tar.gz+, +plan (1).tar.gz+ ... +plan (12).tar.gz+ are recorded as
  # the base plus the run +(1..12)+ instead of twelve separate entries.
  class FamilyLedger
    Segment = Struct.new(:from, :to, :entries, keyword_init: true) do
      def rendered
        if from == to
          "(#{from})"
        else
          "(#{from}..#{to})"
        end
      end
    end

    FamilySummary = Struct.new(:key, :base_path, :base_entries, :segments, :members, keyword_init: true)

    def initialize
      # family_key => { counter => [{ path:, item_id:, role: }] }
      @families = Hash.new do |family_hash, key|
        family_hash[key] = Hash.new { |counter_hash, counter| counter_hash[counter] = [] }
      end
    end

    def record(path, item_id, role)
      key = NameFamily.family_key(path)
      counter = NameFamily.trailing_counter(path)
      @families[key][counter] << { path: path, item_id: item_id, role: role.to_sym }
    end

    def summaries
      @families.map do |key, by_counter|
        base_entries = by_counter[0] || []
        numbered_counters = by_counter.keys.reject { |counter| counter.zero? }.sort
        segments = compress(numbered_counters, by_counter)
        members = by_counter.keys.sort.flat_map { |counter| by_counter[counter] }
        FamilySummary.new(
          key: key,
          base_path: NameFamily.base_path_for(key),
          base_entries: base_entries,
          segments: segments,
          members: members
        )
      end.sort_by(&:base_path)
    end

    def rendered_report
      summaries.map do |summary|
        parts = [summary.base_path]
        unless summary.base_entries.empty?
          occupants = summary.base_entries.map { |entry| "#{entry[:item_id]}:#{entry[:role]}" }.uniq.join(",")
          parts << "base[#{occupants}]"
        end
        summary.segments.each do |segment|
          occupants = segment.entries.flat_map { |entry| "#{entry[:item_id]}:#{entry[:role]}" }.uniq.join(",")
          parts << "#{segment.rendered}[#{occupants}]"
        end
        parts.join(" ")
      end
    end

    private

    def compress(counters, by_counter)
      segments = []
      run_start = nil
      previous = nil
      current_entries = []

      flush = lambda do |from, to, entries|
        segments << Segment.new(from: from, to: to, entries: entries) if from
      end

      counters.each do |counter|
        entries = by_counter[counter]
        if run_start.nil?
          run_start = counter
          previous = counter
          current_entries = entries.dup
        elsif counter == previous + 1
          previous = counter
          current_entries.concat(entries)
        else
          flush.call(run_start, previous, current_entries)
          run_start = counter
          previous = counter
          current_entries = entries.dup
        end
      end
      flush.call(run_start, previous, current_entries)
      segments
    end
  end
end
