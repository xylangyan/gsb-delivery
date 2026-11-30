# frozen_string_literal: true

require "uri"

module Feedjira
  class AtomFeedReconciler
    def initialize(old_entries, new_entries)
      @old_entries = old_entries.dup
      @new_entries = new_entries
      @old_ids = @old_entries.map(&:entry_id)
      @old_addresses = @old_entries.map { |entry| addresses_for(entry) }
    end

    def call
      id_matches = match_by_id
      url_matches = match_by_url(id_matches)

      id_matches.merge(url_matches).each do |new_index, old_index|
        apply_match(@old_entries[old_index], @new_entries[new_index])
      end

      { new_entries: entries_to_archive(id_matches, url_matches) }
    end

    private

    def match_by_id
      matched_old = {}
      matches = {}

      @new_entries.each_with_index do |entry, new_index|
        id = entry.entry_id
        next unless id

        old_index = @old_ids.each_index.find do |index|
          @old_ids[index] == id && !matched_old.key?(index)
        end
        next unless old_index

        matched_old[old_index] = true
        matches[new_index] = old_index
      end

      matches
    end

    def match_by_url(id_matches)
      matched_old = id_matches.values.to_h { |index| [index, true] }
      old_indices = @old_entries.each_index.select do |index|
        @old_ids[index].nil? && !matched_old.key?(index)
      end
      new_indices = @new_entries.each_index.select do |index|
        !id_matches.key?(index) && url_matchable?(index)
      end

      edges = build_edges(old_indices, new_indices)
      @candidate_new_indices = edges.keys.to_h { |index| [index, true] }

      matches = maximum_matching(edges, new_indices).invert
      safe_matches(edges, new_indices, matches.size)
    end

    def url_matchable?(new_index)
      id = @new_entries[new_index].entry_id
      id.nil? || !@old_ids.include?(id)
    end

    def build_edges(old_indices, new_indices)
      new_indices.each_with_object({}) do |new_index, edges|
        addresses = addresses_for(@new_entries[new_index])
        candidates = old_indices.select do |old_index|
          !(@old_addresses[old_index] & addresses).empty?
        end
        edges[new_index] = candidates unless candidates.empty?
      end
    end

    def safe_matches(edges, new_indices, maximum_size)
      return {} if maximum_size.zero?

      edges.each_with_object({}) do |(new_index, old_indices), safe|
        partners = old_indices.select do |old_index|
          matching_size_without(edges, new_indices, new_index, old_index) == maximum_size - 1
        end
        always_matched = matching_size_without(edges, new_indices, new_index) < maximum_size
        safe[new_index] = partners.first if partners.one? && always_matched
      end
    end

    def entries_to_archive(id_matches, url_matches)
      matched_new = id_matches.keys.to_h { |index| [index, true] }
      url_matches.each_key { |index| matched_new[index] = true }
      seen_ids = @old_ids.compact.to_h { |id| [id, true] }
      archived_ids = {}
      archived = []

      @new_entries.each_with_index do |entry, index|
        next if matched_new.key?(index) || @candidate_new_indices.key?(index)

        id = entry.entry_id
        next if id.nil? || seen_ids.key?(id) || archived_ids.key?(id)

        archived_ids[id] = true
        archived << entry
      end

      archived
    end

    def apply_match(old_entry, new_entry)
      adopt_id(old_entry, new_entry.entry_id) if new_entry.entry_id
      return if stale_copy?(old_entry, new_entry)

      identifier = old_entry.entry_id || new_entry.entry_id
      new_entry.instance_variables.each do |ivar|
        old_entry.instance_variable_set(ivar, new_entry.instance_variable_get(ivar))
      end
      adopt_id(old_entry, identifier) if identifier
    end

    def adopt_id(entry, id)
      entry.entry_id = id
    end

    def stale_copy?(old_entry, new_entry)
      old_updated = old_entry.instance_variable_get(:@updated)
      new_updated = new_entry.instance_variable_get(:@updated)
      return new_updated < old_updated if old_updated && new_updated

      old_published = published_at(old_entry)
      new_published = published_at(new_entry)
      old_published && new_published && new_published < old_published
    end

    def published_at(entry)
      entry.instance_variable_get(:@published) || entry.instance_variable_get(:@updated)
    end

    def addresses_for(entry)
      links = entry.respond_to?(:links) ? Array(entry.links) : []
      ([entry.url] + links).compact.map(&:to_s).select { |address| absolute?(address) }.uniq
    end

    def absolute?(address)
      uri = URI.parse(address)
      uri.absolute?
    rescue URI::InvalidURIError
      false
    end

    def maximum_matching(edges, left_indices)
      matched_right = {}

      left_indices.each do |left|
        augment(left, edges, matched_right, {})
      end

      matched_right
    end

    def augment(left, edges, matched_right, visited)
      edges.fetch(left, []).each do |right|
        next if visited[right]

        visited[right] = true
        matched_left = matched_right[right]
        next unless matched_left.nil? || augment(matched_left, edges, matched_right, visited)

        matched_right[right] = left
        return true
      end

      false
    end

    def matching_size_without(edges, left_indices, excluded_left, excluded_right = nil)
      filtered = edges.reject { |left, _| left == excluded_left }
      if excluded_right
        filtered = filtered.transform_values { |rights| rights - [excluded_right] }
      end

      maximum_matching(filtered, left_indices - [excluded_left]).size
    end
  end
end
