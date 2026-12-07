# frozen_string_literal: true

require "json"
require "set"

module Dispatch
  class WorkOrderError < StandardError; end

  # A single original item that enters the ZIP write port as one whole unit.
  #
  # `kind` is :file (a regular UTF-8 relative file with `body`) or :directory
  # (an explicit empty directory entry). `receipt` is the exact ZIP path at
  # which the customer's receipt ticket requires this original to be readable;
  # when omitted it defaults to the requested name.
  Item = Struct.new(
    :id, :approval_index, :requested, :kind, :body, :group_id, :receipt,
    :must_be_first, :note,
    keyword_init: true
  ) do
    def file?
      kind == :file
    end

    def directory?
      kind == :directory
    end

    def signed_path
      receipt || requested
    end

    # The filename string handed to ZipKit::Streamer for this item.
    def wire_name
      if directory?
        requested.end_with?("/") ? requested : "#{requested}/"
      else
        requested
      end
    end

    # Path namespace used for receipt comparison (directory trailing slash
    # is not part of the PathSet key).
    def normalized_signed_path
      Item.normalize_path(signed_path)
    end

    def self.normalize_path(path)
      path.to_s.delete_suffix("/")
    end
  end

  Window = Struct.new(:id, :label, :cost, :approval_index, keyword_init: true)

  Group = Struct.new(:id, :label, :member_ids, :approval_index, keyword_init: true)

  # A ticketed ordering constraint. `kind` is :before (the `before_id`
  # original must enter the port before `after_id`) or :first (`id` must be
  # the very first successful registration).
  Constraint = Struct.new(:kind, :before_id, :after_id, :id, :note, keyword_init: true)

  # A parsed approval sheet: items, candidate time windows with fees,
  # signed-together delivery groups and receipt/order constraints.
  class WorkOrder
    attr_reader :title, :ticket, :cost_mode, :items, :windows, :groups,
                :constraints, :source_path

    def initialize(hash, source_path: nil)
      @source_path = source_path
      @ticket = hash["ticket"].to_s
      @title = hash["title"].to_s
      @cost_mode = hash["cost_mode"] || "flat"
      unless %w[flat per_block].include?(@cost_mode)
        raise WorkOrderError, "Unknown cost_mode #{@cost_mode.inspect}"
      end

      @windows = Array(hash["windows"]).map.with_index do |raw, index|
        Window.new(
          id: raw.fetch("id").to_s,
          label: raw["label"].to_s,
          cost: Integer(raw.fetch("cost")),
          approval_index: Integer(raw["approval_index"] || index)
        )
      end
      @windows.sort_by!(&:approval_index)

      @groups = Array(hash["groups"]).map.with_index do |raw, index|
        Group.new(
          id: raw.fetch("id").to_s,
          label: raw["label"].to_s,
          member_ids: Array(raw.fetch("member_ids")).map(&:to_s),
          approval_index: Integer(raw["approval_index"] || index)
        )
      end
      @groups.sort_by!(&:approval_index)

      @items = Array(hash["items"]).map.with_index do |raw, index|
        build_item(raw, index)
      end
      @items.sort_by!(&:approval_index)

      @constraints = Array(hash["constraints"]).map do |raw|
        kind = raw["kind"].to_s
        unless %w[before first].include?(kind)
          raise WorkOrderError, "Unknown constraint kind #{kind.inspect}"
        end
        Constraint.new(
          kind: kind.to_sym,
          before_id: raw["before_id"]&.to_s,
          after_id: raw["after_id"]&.to_s,
          id: raw["id"]&.to_s,
          note: raw["note"]&.to_s
        )
      end

      validate!
      index_references!
    end

    def self.load_json(path)
      new(JSON.parse(File.read(path, encoding: "UTF-8")), source_path: path)
    end

    def item(id)
      @items_by_id.fetch(id.to_s) { raise WorkOrderError, "Unknown item #{id.inspect}" }
    end

    def window(id)
      @windows_by_id.fetch(id.to_s) { raise WorkOrderError, "Unknown window #{id.inspect}" }
    end

    def group(id)
      @groups_by_id.fetch(id.to_s) { raise WorkOrderError, "Unknown group #{id.inspect}" }
    end

    def item_ids
      @items.map(&:id)
    end

    # Decision units: a signed group is one indivisible block; every other
    # item is a singleton block. Blocks are ordered by their earliest
    # approval-sheet index for deterministic enumeration/tie-breaking.
    def blocks
      grouped = {}
      @groups.each do |group|
        grouped[group.id] = Block.new(
          id: group.id,
          group: group,
          member_ids: group.member_ids.dup
        )
      end
      @items.each do |item|
        next if item.group_id && grouped.key?(item.group_id)
        if item.group_id
          raise WorkOrderError,
                "Item #{item.id} references unknown group #{item.group_id.inspect}"
        end
        grouped[item.id] = Block.new(id: item.id, group: nil, member_ids: [item.id])
      end
      grouped.values.sort_by { |block| block.member_ids.map { |mid| item(mid).approval_index }.min }
    end

    private

    def build_item(raw, index)
      requested = raw.fetch("requested").to_s
      kind = (raw["kind"] || "file").to_s
      unless %w[file directory].include?(kind)
        raise WorkOrderError, "Item #{raw["id"]} has unknown kind #{kind.inspect}"
      end
      validate_relative_name!(requested, raw["id"])
      if kind == "file" && requested.end_with?("/")
        raise WorkOrderError, "File item #{raw["id"]} requested a directory-style name #{requested.inspect}"
      end
      Item.new(
        id: raw.fetch("id").to_s,
        approval_index: Integer(raw["approval_index"] || index),
        requested: requested,
        kind: kind.to_sym,
        body: raw["body"].to_s.b,
        group_id: raw["group_id"]&.to_s,
        receipt: raw["receipt"]&.to_s,
        must_be_first: bool(raw["must_be_first"]),
        note: raw["note"]
      )
    end

    def bool(value)
      value == true || value.to_s == "true"
    end

    def validate_relative_name!(name, item_id)
      unless name.valid_encoding?
        raise WorkOrderError, "Item #{item_id} name is not valid UTF-8: #{name.inspect}"
      end
      raise WorkOrderError, "Item #{item_id} name must not be empty" if name.empty?
      raise WorkOrderError, "Item #{item_id} name must be relative, got #{name.inspect}" if name.start_with?("/")
      raise WorkOrderError, "Item #{item_id} name must not contain NUL" if name.include?("\0")
      components = name.delete_suffix("/").split("/", -1)
      if components.any? { |component| component.empty? }
        raise WorkOrderError, "Item #{item_id} name has empty path component: #{name.inspect}"
      end
      if components.include?("..") || components.include?(".")
        raise WorkOrderError, "Item #{item_id} name must not contain . or .. components: #{name.inspect}"
      end
    end

    def validate!
      ids = @items.map(&:id)
      raise WorkOrderError, "Duplicate item ids: #{ids.group_by { |i| i }.select { |_, v| v.size > 1 }.keys}" if ids.uniq.size != ids.size

      @groups.each do |group|
        group.member_ids.each do |member|
          raise WorkOrderError, "Group #{group.id} references unknown item #{member.inspect}" unless @items.any? { |i| i.id == member }
        end
        group.member_ids.each_cons(2) { |a, b| }
      end
      @items.each do |item|
        next unless item.group_id
        group = @groups.find { |g| g.id == item.group_id }
        raise WorkOrderError, "Item #{item.id} references unknown group #{item.group_id.inspect}" unless group
        unless group.member_ids.include?(item.id)
          raise WorkOrderError, "Item #{item.id} declares group #{item.group_id} but is not a member"
        end
      end
      @constraints.each do |constraint|
        case constraint.kind
        when :before
          raise WorkOrderError, "before constraint needs before_id/after_id" unless constraint.before_id && constraint.after_id
          raise WorkOrderError, "Constraint references unknown item #{constraint.before_id}" unless @items.any? { |i| i.id == constraint.before_id }
          raise WorkOrderError, "Constraint references unknown item #{constraint.after_id}" unless @items.any? { |i| i.id == constraint.after_id }
        when :first
          target = constraint.id || constraint.before_id
          raise WorkOrderError, "first constraint needs id" unless target
          raise WorkOrderError, "Constraint references unknown item #{target}" unless @items.any? { |i| i.id == target }
        end
      end
    end

    def index_references!
      @items_by_id = @items.each_with_object({}) { |item, map| map[item.id] = item }
      @windows_by_id = @windows.each_with_object({}) { |window, map| map[window.id] = window }
      @groups_by_id = @groups.each_with_object({}) { |group, map| map[group.id] = group }
    end
  end

  # An indivisible dispatch unit: a signed group or a singleton item.
  Block = Struct.new(:id, :group, :member_ids, keyword_init: true) do
    def group?
      !group.nil?
    end
  end
end
