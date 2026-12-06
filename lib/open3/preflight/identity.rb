# frozen_string_literal: true

require "fileutils"
require "pathname"

module Open3
  module Preflight
    # Observes pre-opened receiver handles and determines the *real* write
    # topology. Path sets and file names are deliberately not used as the
    # identity:
    #
    #   * +IO#dup+ (or dup2 at the fd layer) creates a new fd number that
    #     references the same open file description, so both handles share one
    #     file offset. Writes through them append at the same moving position
    #     and the two receiver names collapse into one sink.
    #   * Two independent +File.open+ calls to the same path create two open
    #     file descriptions with independent offsets. Writes at offset zero
    #     overwrite each other and bytes are lost, even though the two names
    #     look like two receivers.
    #   * Distinct files (even with identical seeded content) have distinct
    #     +[device, inode]+ identities.
    #
    # Sharing is detected behaviourally with a non-destructive seek probe and
    # corroborated by +stat+ identity, so the classification does not rely
    # on path drawing.
    class IdentityAudit
      PROBE_OFFSET = 1_048_576

      attr_reader :handles, :inode_groups, :position_groups, :classifications

      def initialize
        @handles = []
        @inode_groups = {}
        @position_groups = []
        @classifications = []
        @io_registry = {}
      end

      # Audit an array of +ReceiverSlot+ objects that carry live +io+ handles.
      # Positions are restored after the seek probe; no bytes are written.
      def audit_slots(slots, source: :given)
        slots.each do |slot|
          next unless slot.io.respond_to?(:fileno) && !slot.io.closed?
          @handles << describe_handle(slot, slot.io, source)
        end
        classify!
        self
      end

      # Audit concrete IO objects associated with a candidate's trial replicas.
      # +bindings+ is an array of [slot, io] pairs.
      def audit_pairs(pairs, source: :replica)
        pairs.each do |slot, io|
          next unless io.respond_to?(:fileno) && !io.closed?
          @handles << describe_handle(slot, io, source)
        end
        classify!
        self
      end

      def shared_position?(io_a, io_b)
        return false unless regular_file_io?(io_a) && regular_file_io?(io_b)
        original_a = safe_pos(io_a) || 0
        original_b = safe_pos(io_b) || 0
        probe = PROBE_OFFSET
        probe += 1 while probe == original_a || probe == original_b
        begin
          io_a.seek(probe, IO::SEEK_SET)
          moved = safe_pos(io_b)
          moved == probe
        rescue Errno::ESPIPE, IOError, Errno::EINVAL, Errno::EINVAL
          false
        ensure
          begin
            io_a.seek(original_a, IO::SEEK_SET)
          rescue StandardError
            nil
          end
          begin
            io_b.seek(original_b, IO::SEEK_SET) if safe_pos(io_b) != original_b
          rescue StandardError
            nil
          end
        end
      end

      # Returns the set of slot ids that share one write position with
      # +slot_id+ among the audited handles of the same source.
      def sharing_partners(slot_id, source: :given)
        mine = handles_for(slot_id, source).first
        return [] unless mine
        partners = []
        handles.select { |h| h.source == source && h.slot_id != slot_id }.each do |other|
          io = io_for(h)
          next unless io
          partners << other.slot_id if shared_position?(io, io_for(mine))
        end
        partners
      end

      def findings_for_bindings(bound_slot_ids, source: :given)
        findings = []
        bound = bound_slot_ids.map { |id| handles_for(id, source) }.flatten
        bound_inodes = bound.group_by { |h| h.inode_group }
        bound_inodes.each do |inode_group, group_handles|
          next if group_handles.size < 2
          pos_groups = position_groups_for(group_handles)
          if pos_groups.size == 1
            ids = pos_groups.first.map(&:slot_id)
            findings << {
              code: "receiver_shared_position",
              kind: :dup_shared_offset,
              severity: :reject,
              slot_ids: ids,
              inode_group: inode_group,
              message: "接收件 #{ids.join("、")} 的预开句柄经 dup 共用同一个打开文件描述与写入位置，" \
                       "两个接收件实际归并为一个写入位置（fd=#{group_handles.map(&:fileno).join("/")}，" \
                       "dev:inode=#{group_handles.first.device}:#{group_handles.first.inode}）"
            }
          else
            pos_groups.each do |pg|
              next if pg.size < 2
              ids = pg.map(&:slot_id)
              findings << {
                code: "receiver_shared_position",
                kind: :dup_shared_offset,
                severity: :reject,
                slot_ids: ids,
                inode_group: inode_group,
                message: "接收件 #{ids.join("、")} 的句柄共用写入位置（dup），归并为一件"
              }
            end
            separate = group_handles.map(&:slot_id)
            findings << {
              code: "receiver_same_inode_independent",
              kind: :same_file_independent_offsets,
              severity: :reject,
              slot_ids: separate,
              inode_group: inode_group,
              position_groups: pos_groups.map { |pg| pg.map(&:slot_id) },
              message: "接收件 #{separate.join("、")} 是对同一文件（dev:inode=#{group_handles.first.device}:#{group_handles.first.inode}）" \
                       "的独立打开，各自维护文件偏移；并发/顺序写入会在同一偏移互相覆盖而丢字，" \
                       "不能把两个名字当作两件接收件"
            }
          end
        end
        findings
      end

      def to_h
        {
          handles: @handles.map(&:to_h),
          inode_groups: @inode_groups,
          position_groups: @position_groups.map { |g| g.map { |h| h.slot_id } },
          classifications: @classifications
        }
      end

      private

      def describe_handle(slot, io, source)
        stat = io.stat rescue nil
        pos_before = safe_pos(io)
        info = HandleInfo.new(
          slot_id: slot.id,
          label: slot.label,
          source: source.to_s,
          fileno: (io.fileno rescue nil),
          inspect_text: io.inspect,
          path: (io.path rescue (slot.formal_path || slot.replica_path)),
          device: stat&.dev,
          inode: stat&.ino,
          position: pos_before,
          notes: []
        )
        info.inode_group = "#{info.device}:#{info.inode}" if info.inode
        @io_registry[info.object_id] = io
        info
      end

      def classify!
        by_inode = @handles.group_by(&:inode_group)
        @inode_groups = by_inode.transform_values { |hs| hs.map(&:slot_id) }

        # Union-find over behavioural shared-offset pairs within each inode.
        parent = {}
        @handles.each { |h| parent[h.object_id] = h.object_id }
        find = lambda do |x|
          while parent[x] != x
            parent[x] = parent[parent[x]]
            x = parent[x]
          end
          x
        end
        union = lambda do |a, b|
          ra, rb = find.call(a), find.call(b)
          parent[rb] = ra if ra != rb
        end

        by_inode.each_value do |group|
          group.each_with_index do |h, i|
            (i + 1...group.size).each do |j|
              other = group[j]
              io_a = io_for(h)
              io_b = io_for(other)
              next unless io_a && io_b
              if shared_position?(io_a, io_b)
                union.call(h.object_id, other.object_id)
                h.sharing = "shared-offset"
                other.sharing = "shared-offset"
              else
                h.sharing ||= "independent-offset"
                other.sharing ||= "independent-offset"
              end
            end
          end
        end

        clusters = @handles.group_by { |h| find.call(h.object_id) }.values
        @position_groups = clusters
        clusters.each do |cluster|
          cluster.each { |h| h.position_group = cluster.map(&:slot_id).sort.join("|") }
        end

        @classifications = @handles.map do |h|
          same_inode = by_inode[h.inode_group] || []
          shared = same_inode.count { |other| other.position_group == h.position_group } > 1
          {
            slot: h.slot_id,
            source: h.source,
            fileno: h.fileno,
            inode_group: h.inode_group,
            position: h.position,
            topology: if same_inode.size > 1 && shared
                        "dup_shared_write_position"
                      elsif same_inode.size > 1
                        "same_file_independent_offsets"
                      else
                        "distinct_file_identity"
                      end
          }
        end
      end

      def position_groups_for(handles)
        handles.group_by(&:position_group).values
      end

      def handles_for(slot_id, source)
        @handles.select { |h| h.slot_id == slot_id && h.source == source.to_s }
      end

      def io_for(info)
        @io_registry[info.object_id]
      end

      def regular_file_io?(io)
        return false unless io.respond_to?(:stat)
        io.stat.file?
      rescue StandardError
        false
      end

      def safe_pos(io)
        io.pos
      rescue StandardError
        nil
      end
    end
  end
end
