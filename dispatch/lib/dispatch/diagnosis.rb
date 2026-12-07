# frozen_string_literal: true

require_relative "replay"

module Dispatch
  # One candidate sending order replayed through the scratch frozen port,
  # together with per-receipt readability verdicts.
  Trial = Struct.new(:label, :sequence, :replay, :receipt_results, :note, keyword_init: true) do
    def all_receipts_readable?
      receipt_results.all? { |result| result[:readable] }
    end
  end

  # An order-independent collision between two sign-off requirements that no
  # permutation can resolve: the same ZIP path is required as a file by one
  # original and as a directory (an explicit empty dir or an implicit
  # ancestor of another entry's path) by another.
  IrreducibleCollision = Struct.new(
    :signed_path, :file_item_id, :file_receipt, :directory_item_id,
    :directory_path, :relation, :explanation, keyword_init: true
  )

  # Explains why a work order cannot satisfy every receipt, running the
  # meaningful candidate orders (approval-sheet order, the narrative orders
  # and the planner's best effort) through the real ZipKit semantics.
  class Diagnosis
    def initialize(work_order)
      @work_order = work_order
      @trials = []
      @collisions = []
    end

    attr_reader :trials, :collisions

    def run_standard_trials
      add_trial("审批单原序", @work_order.item_ids)
      add_trial("叙事推荐序 A→C→B→D", narrative_sequence) if narrative_sequence
      add_trial("冲突对照 D 先于 B", reversed_conflict_sequence) if reversed_conflict_sequence
      add_trial("坏序 A→B 先到", bad_first_sequence) if bad_first_sequence
      find_irreducible_collisions!
      self
    end

    def add_trial(label, sequence, note: nil)
      replay = Replay.new
      sequence.each { |item_id| replay.place(@work_order.item(item_id)) }
      results = @work_order.items.map do |item|
        event = replay.events.find { |e| e.item_id == item.id && e.placed? }
        readable = !event.nil? && event.normalized_hit == item.normalized_signed_path
        {
          item_id: item.id,
          requested: item.requested,
          signed_path: item.signed_path,
          actual_hit: event&.hit,
          role: event&.role,
          status: event&.status,
          readable: readable,
          blocking_event: blocking_event(replay, item)
        }
      end
      @trials << Trial.new(label: label, sequence: sequence, replay: replay,
                           receipt_results: results, note: note)
      self
    end

    # The decisive causal chain for the headline collision: in the order the
    # desk would naturally attempt (group/approval order with the proven
    # A,C,B prefix), which actual first write occupies the signed location
    # that a later mandatory original needs as a directory.
    def headline_cause
      collision = @collisions.first
      return nil unless collision

      trial = @trials.find { |candidate| candidate.label.include?("推荐序") } || @trials.first
      return nil unless trial

      blocking = trial.replay.events.find do |event|
        event.rejected? && event.clash_path == collision.signed_path
      end
      if blocking
        owner = trial.replay.occupancy[collision.signed_path]
        owner_id = owner&.dig(:item_id)
        owner_hit = owner_id ? trial.replay.hit_for(owner_id) : nil
        owner_role = owner&.dig(:role)
        return {
          signed_path: collision.signed_path,
          blocked_item_id: blocking.item_id,
          first_write_item_id: owner_id,
          first_write_hit: owner_hit,
          first_write_role: owner_role,
          trial_label: trial.label,
          cause: "在顺序“#{trial.label}”中，原件 #{owner_id} 的实际写口动作先把签收位置 " \
                 "#{collision.signed_path.inspect} 注册为#{owner_role == :file ? "文件（命中 #{owner_hit.inspect}）" : "目录"}；" \
                 "随后 #{blocking.item_id} 写入 #{blocking.wire_name.inspect} 时，" \
                 "ZipKit::PathSet 以 #{blocking.error_class} 拒绝该动作（未写本地头、未占名）。"
        }
      end

      # No rejection in this trial: the later file claimant was silently
      # renumbered away because the directory-owning write came first.
      displaced = trial.receipt_results.find do |result|
        !result[:readable] && result[:item_id] == collision.file_item_id.split(",").first
      end
      dir_owner_event = trial.replay.events.find { |event| event.item_id == collision.directory_item_id && event.placed? }
      {
        signed_path: collision.signed_path,
        blocked_item_id: collision.file_item_id,
        first_write_item_id: collision.directory_item_id,
        first_write_hit: dir_owner_event&.hit,
        first_write_role: :directory,
        trial_label: trial.label,
        cause: "在顺序“#{trial.label}”中，原件 #{collision.directory_item_id} 先写入 " \
               "#{collision.directory_path.inspect}，其目录角色占住签收位置 #{collision.signed_path.inspect}；" \
               "#{collision.file_item_id} 的重命名探测跳过该候选，实际落到 " \
               "#{displaced&.dig(:actual_hit).inspect}，因此 B 的签收路径不可读（写口不报错，但签收失败）。"
      }
    end

    def to_h
      {
        ticket: @work_order.ticket,
        irreducible_collisions: @collisions.map(&:to_h),
        headline_cause: headline_cause,
        trials: @trials.map do |trial|
          {
            label: trial.label,
            sequence: trial.sequence,
            all_receipts_readable: trial.all_receipts_readable?,
            receipt_results: trial.receipt_results,
            events: trial.replay.events.map(&:to_h)
          }
        end
      }
    end

    private

    def blocking_event(replay, item)
      event = replay.events.find { |e| e.item_id == item.id }
      return nil unless event&.rejected?
      { clash_path: event.clash_path, clash_occupant: event.clash_occupant,
        clash_role: event.clash_role, error_class: event.error_class }
    end

    # Builds the narrative sequences from item ids when the named actors exist.
    def narrative_sequence
      ids = @work_order.item_ids
      needed = %w[A B C D]
      return nil unless needed.all? { |id| ids.include?(id) }
      ["A", "C", "B", "D"]
    end

    def reversed_conflict_sequence
      ids = @work_order.item_ids
      return nil unless %w[A B C D].all? { |id| ids.include?(id) }
      ["A", "C", "D", "B"]
    end

    def bad_first_sequence
      ids = @work_order.item_ids
      return nil unless %w[A B C].all? { |id| ids.include?(id) }
      ["A", "B", "C"]
    end

    def find_irreducible_collisions!
      file_claims = {}
      directory_claims = []

      @work_order.items.each do |item|
        signed = item.normalized_signed_path
        if item.file?
          file_claims[signed] ||= []
          file_claims[signed] << item
        else
          directory_claims << { item: item, path: signed, relation: :explicit_directory }
        end

        # A file entry whose requested/signed path lives under a numbered
        # prefix makes that prefix path a directory namespace.
        if item.file?
          parent = parent_path(item.requested)
          parent_receipt = parent_path(item.signed_path)
          [parent, parent_receipt].compact.uniq.each do |prefix|
            next if prefix.nil? || prefix.empty?
            directory_claims << { item: item, path: Item.normalize_path(prefix), relation: :implicit_parent }
          end
        end
      end

      # Two different originals signed to the exact same file path.
      file_claims.each do |path, claimants|
        next if claimants.size < 2
        @collisions << IrreducibleCollision.new(
          signed_path: path,
          file_item_id: claimants.map(&:id).join(","),
          file_receipt: path,
          directory_item_id: nil,
          directory_path: nil,
          relation: :duplicate_file_receipt,
          explanation: "两个原件都被签在同一个文件路径 #{path.inspect}；冻结重命名只会把后写者改号，" \
                       "不可能让两个原件都在该路径可读。"
        )
      end

      # A file signed at P versus an original that requires P as a directory.
      file_claims.each do |path, claimants|
        directory_claims.each do |claim|
          next unless claim[:path] == path
          claimants.each do |file_item|
            next if file_item.id == claim[:item].id
            @collisions << IrreducibleCollision.new(
              signed_path: path,
              file_item_id: file_item.id,
              file_receipt: file_item.signed_path,
              directory_item_id: claim[:item].id,
              directory_path: claim[:item].wire_name,
              relation: claim[:relation],
              explanation: "签收位置 #{path.inspect} 被 #{file_item.id} 要求作为文件可读，" \
                           "又被 #{claim[:item].id} 的#{claim[:relation] == :explicit_directory ? "空目录条目" : "文件父目录"}" \
                           "要求作为目录；同一 ZIP 路径不能同时是文件和目录，任何发送顺序都只能满足一侧。"
            )
          end
        end
      end

      @collisions.uniq! { |c| [c.signed_path, c.file_item_id, c.directory_item_id, c.relation] }
    end

    def parent_path(path)
      components = path.delete_suffix("/").split("/")
      return nil if components.size <= 1
      components[0...-1].join("/")
    end
  end
end
