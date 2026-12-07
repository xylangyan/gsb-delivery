# frozen_string_literal: true

require_relative "model"
require_relative "name_family"

module Dispatch
  # One attempted whole-item entry through the write port, with the exact
  # requested name, the name the frozen renamer actually assigned, the role
  # the PathSet registered and the candidate probes that were blocked by
  # earlier successful originals.
  PlacementEvent = Struct.new(
    :item_id, :registration_order, :requested, :wire_name, :hit, :role,
    :renamed, :probes, :blockers, :status, :error_class, :error_message,
    :clash_path, :clash_occupant, :clash_role,
    keyword_init: true
  ) do
    def placed?
      status == :placed
    end

    def rejected?
      status == :rejected
    end

    def normalized_hit
      Item.normalize_path(hit.to_s)
    end

    def to_h
      {
        item_id: item_id,
        registration_order: registration_order,
        requested: requested,
        wire_name: wire_name,
        hit: hit,
        role: role,
        renamed: renamed,
        probes: probes,
        blockers: blockers,
        status: status,
        error_class: error_class,
        error_message: error_message,
        clash_path: clash_path,
        clash_occupant: clash_occupant,
        clash_role: clash_role
      }
    end
  end

  # A scratch simulation of the frozen ZipKit write port. Every placement
  # delegates the naming decision to the real
  # +ZipKit::UniquifyFilename+ and the real +ZipKit::PathSet+, so planning
  # never re-implements (and cannot drift from) the shipped behaviour.
  #
  # Rehearsal state is transactional: {#snapshot}/{#restore} lets the search
  # branch freely, and a rejected attempt is rolled back so unpublished
  # attempts never occupy names or consume registration sequence numbers.
  class Replay
    attr_reader :path_set, :occupancy, :events

    def initialize
      @path_set = ZipKit::PathSet.new
      # path (as stored by PathSet, directory keys without trailing slash)
      # => { item_id:, role: :file | :directory }
      @occupancy = {}
      @events = []
      @successful_count = 0
    end

    def snapshot
      [
        Set.new(@path_set.instance_variable_get(:@known_files)),
        Set.new(@path_set.instance_variable_get(:@known_directories)),
        @occupancy.dup,
        @events.size,
        @successful_count
      ]
    end

    def restore(snapshot)
      files, directories, occupancy_copy, event_size, successful_count = snapshot
      @path_set.instance_variable_set(:@known_files, files)
      @path_set.instance_variable_set(:@known_directories, directories)
      @occupancy = occupancy_copy
      @events = @events.slice(0, event_size)
      @successful_count = successful_count
    end

    # Rolls back only the registry state after a rejected attempt, keeping
    # the rejection event in the trace log (a failed write must neither
    # occupy names nor consume a registration number).
    def restore_registry(snapshot)
      files, directories, occupancy_copy, _event_size, _successful_count = snapshot
      @path_set.instance_variable_set(:@known_files, files)
      @path_set.instance_variable_set(:@known_directories, directories)
      @occupancy = occupancy_copy
    end

    # Pure preview of what placing `item` would do, without mutating state.
    # Returns a PlacementEvent-like hash with :hit, :probes, :blockers and
    # :clash (nil when the PathSet would accept the entry).
    def preview(item)
      wire = item.wire_name
      chain = NameFamily.probe_chain(wire, ->(candidate) { @path_set.include?(candidate) })
      hit = ZipKit::UniquifyFilename.call(wire, @path_set)
      blockers = []
      if @path_set.include?(wire)
        base_occupant = @occupancy[Item.normalize_path(wire)] || @occupancy[wire]
        blockers << { path: wire, item_id: base_occupant&.dig(:item_id), role: base_occupant&.dig(:role) }
      end
      chain.select { |probe| probe[:occupied] }.each do |probe|
        occupant = @occupancy[Item.normalize_path(probe[:candidate])] ||
                   @occupancy[probe[:candidate]]
        blockers << {
          path: probe[:candidate],
          item_id: occupant&.dig(:item_id),
          role: occupant&.dig(:role)
        }
      end
      clash = detect_clash(hit)
      {
        item: item,
        wire_name: wire,
        chain: chain,
        hit: hit,
        renamed: hit != wire,
        blockers: blockers,
        clash: clash,
        eligible_for_receipt: clash.nil? && Item.normalize_path(hit) == item.normalized_signed_path
      }
    end

    # Places one item for real on this scratch registry. A PathSet conflict
    # is captured as a rejected event and the registry is restored to the
    # pre-attempt snapshot (matching the Streamer's rollback semantics).
    def place(item)
      state_snapshot = snapshot
      preview_info = preview(item)
      hit = preview_info[:hit]
      role = item.directory? ? :directory : :file

      event = PlacementEvent.new(
        item_id: item.id,
        registration_order: nil,
        requested: item.requested,
        wire_name: preview_info[:wire_name],
        hit: hit,
        role: role,
        renamed: preview_info[:renamed],
        probes: preview_info[:chain],
        blockers: preview_info[:blockers],
        status: :placed
      )

      begin
        @path_set.add_directory_or_file_path(hit)
      rescue ZipKit::PathSet::Conflict => error
        clash = preview_info[:clash] || detect_clash(hit)
        event.status = :rejected
        event.error_class = error.class.name
        event.error_message = error.message.lines.first&.strip
        if clash
          event.clash_path = clash[:path]
          event.clash_occupant = clash[:occupant_id]
          event.clash_role = clash[:role]
        end
        @events << event
        restore_registry(state_snapshot)
        return event
      end

      register_new_paths(item, state_snapshot)
      @successful_count += 1
      event.registration_order = @successful_count
      @events << event
      event
    end

    def hit_for(item_id)
      @events.reverse.find { |event| event.item_id == item_id && event.placed? }&.hit
    end

    # Builds the compressed family ledger from the current occupancy.
    def family_ledger
      ledger = FamilyLedger.new
      @occupancy.each do |path, info|
        ledger.record(path, info[:item_id], info[:role])
      end
      ledger
    end

    private

    def register_new_paths(item, snapshot)
      before_files, before_directories, = snapshot
      current_files = @path_set.instance_variable_get(:@known_files)
      current_directories = @path_set.instance_variable_get(:@known_directories)

      (current_files - before_files).each do |path|
        @occupancy[path] = { item_id: item.id, role: :file }
      end
      (current_directories - before_directories).each do |path|
        @occupancy[path] = { item_id: item.id, role: :directory }
      end
    end

    # Replicates PathSet's file/directory clobber checks against the current
    # occupancy so the report can name the exact signed path and the earlier
    # write that owns it. Returns nil when the entry would be accepted.
    def detect_clash(wire_hit)
      normalized = Item.normalize_path(wire_hit)
      file_set = @path_set.instance_variable_get(:@known_files)
      directory_set = @path_set.instance_variable_get(:@known_directories)
      components = normalized.split("/").reject(&:empty?)
      prefixes = components.each_with_object([]) do |component, seen|
        seen << [seen.last, component].compact.join("/")
      end

      if wire_hit.end_with?("/")
        # An explicit directory entry walks every prefix, including itself,
        # because add_directory_path checks each ancestor against known files.
        prefixes.each do |prefix|
          next unless file_set.include?(prefix)
          occupant = @occupancy[prefix]
          return { path: prefix, role: :file, occupant_id: occupant&.dig(:item_id), kind: :directory_clobbers_file }
        end
        return nil
      end

      if file_set.include?(normalized)
        occupant = @occupancy[normalized]
        return { path: normalized, role: :file, occupant_id: occupant&.dig(:item_id), kind: :duplicate_file }
      end

      if directory_set.include?(normalized)
        occupant = @occupancy[normalized]
        return { path: normalized, role: :directory, occupant_id: occupant&.dig(:item_id), kind: :file_clobbers_directory }
      end

      # A file implicitly registers all parent directories; a parent prefix
      # that is already a file is the DirectoryClobbersFile collision.
      prefixes[0...-1].each do |prefix|
        next unless file_set.include?(prefix)
        occupant = @occupancy[prefix]
        return { path: prefix, role: :file, occupant_id: occupant&.dig(:item_id), kind: :directory_clobbers_file }
      end
      nil
    end
  end
end
