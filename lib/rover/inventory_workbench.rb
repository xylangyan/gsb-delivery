module Rover
  # Coordinates the inventory analysis workbench described by the scenario:
  # one original detail view (the source reference), any number of active
  # analysis tables built from that same detail through the public DataFrame
  # entry point, two grouping calibers (location; location plus shift),
  # incremental delta maintenance, and independently archived reports.
  #
  # Active frames are ordinary Rover::DataFrame objects sharing the detail's
  # column vectors at creation. Replacing a column on one frame
  # (`frame[:location] = new_values`) only swaps that frame's reference; the
  # detail and other frames keep using the original column.
  class InventoryWorkbench
    DEFAULT_VALUE_COLUMN = "qty"

    DIMENSIONS = {
      location: ["location"],
      location_shift: ["location", "shift"],
      "location" => ["location"],
      "location_shift" => ["location", "shift"],
      "库位" => ["库位"],
      "库位、班次" => ["库位", "班次"]
    }.freeze

    attr_reader :detail, :archive, :frames

    def initialize(detail, archive: nil)
      unless detail.is_a?(DataFrame)
        raise ArgumentError, "Detail must be a Rover::DataFrame"
      end

      @detail = detail
      @archive = archive || ReportArchive.new
      @frames = {}
      @trackers = {}
    end

    # Creates and registers an active analysis table. Without `columns` the
    # frame shares every detail vector; with `columns` it shares only the
    # selected columns (the same Vector objects, not copies).
    def add_frame(name, columns: nil)
      frame =
        if columns
          DataFrame.new(@detail[Array(columns)])
        else
          DataFrame.new(@detail)
        end
      @frames[name.to_s] = frame
      frame
    end

    def frame(name)
      @frames[name.to_s] or raise KeyError.new("Missing analysis frame: #{name}", receiver: self, key: name)
    end

    def frame?(name)
      @frames.key?(name.to_s)
    end

    def frame_names
      @frames.keys
    end

    # Applies a correction to one row of the original detail view and updates
    # every maintained incremental grouping for the affected row index.
    def correct(index, changes)
      apply_changes([[index, changes]])
      self
    end

    # Applies a batch of row corrections. `updates` is an array of hashes,
    # each with an `:index` (or `"index"`/`:row`/`"row"`) and the columns to
    # change, e.g. `[{index: 3, "location" => "L1", "qty" => 45}]`. It also
    # accepts `[[index, changes], ...]` pairs or a `{index => changes}` hash.
    def correct_rows(updates)
      apply_changes(updates)
      self
    end
    alias_method :apply_corrections, :correct_rows

    # Applies row corrections and applies targeted deltas to every maintained
    # incremental grouping. Returns the changed row indexes.
    def apply_changes(updates)
      changed_indexes = []
      normalize_updates(updates).each do |index, changes|
        index = index.to_i
        changes.each do |column, new_value|
          @detail[column.to_s][index] = new_value
        end
        changed_indexes << index
      end
      sync_trackers(changed_indexes)
      changed_indexes
    end

    # Notifies the workbench that rows were edited directly through the detail
    # reference (for example `detail[:qty][i] = value`), so incremental groups
    # can apply targeted deltas without rebuilding unaffected groups.
    def note_changes(indices)
      sync_trackers(Array(indices).flatten)
      self
    end

    # Resolves a dimension preset (`:location`, `:location_shift`) or an
    # explicit array of grouping columns.
    def dimension_columns(dimension)
      columns = DIMENSIONS[dimension] || DIMENSIONS[dimension.to_s] || dimension
      Array(columns).flatten.map(&:to_s)
    end

    # Authoritative current subtotals for a frame and dimension, recomputed
    # from that frame's own current rows with the real grouping logic.
    def subtotals(frame_name, dimension, value: DEFAULT_VALUE_COLUMN)
      frame_df = frame(frame_name)
      keys = dimension_columns(dimension)
      value_column = value&.to_s

      counts = frame_df.group(*keys).count
      return counts if value_column.nil?

      sums = frame_df.group(*keys).sum(value_column)
      count_rows = counts.to_a
      sum_vector = sums["sum_#{value_column}"]
      combined = count_rows.each_with_index.map do |row, index|
        row.merge("sum_#{value_column}" => sum_vector[index])
      end
      DataFrame.new(combined)
    end
    alias_method :subtotal, :subtotals

    # Returns (creating on first use) the incremental group maintainer for a
    # frame/dimension. It reads the frame's current columns, so a column
    # replaced on that frame is respected.
    def tracker(frame_name, dimension, value: DEFAULT_VALUE_COLUMN)
      keys = dimension_columns(dimension)
      key = [frame_name.to_s, keys, value&.to_s]
      @trackers[key] ||= IncrementalGroup.new(frame(frame_name), keys, value: value)
    end

    # Current subtotals from the incremental maintainer. Call `correct` /
    # `correct_rows` / `note_changes` after edits so its deltas are applied.
    def incremental_subtotals(frame_name, dimension, value: DEFAULT_VALUE_COLUMN)
      tracker(frame_name, dimension, value: value).to_df
    end

    # Computes the values actually issued now and stores an independent snapshot
    # in the archive. Archived reports never participate in later corrections.
    def publish_report(report_name, frame_name, dimension, value: DEFAULT_VALUE_COLUMN)
      report = subtotals(frame_name, dimension, value: value)
      @archive.publish(report_name, report)
      @archive.fetch(report_name)
    end
    alias_method :archive_report, :publish_report

    def report(name)
      @archive.fetch(name)
    end

    def archived?(name)
      @archive.include?(name)
    end

    def save_report(name, path)
      @archive.save_csv(name, path)
    end

    def load_report(name, path)
      @archive.load_csv(name, path)
    end

    private

    def normalize_updates(updates)
      case updates
      when Array
        updates.map do |update|
          if update.is_a?(Hash)
            index = update[:index] || update["index"] || update[:row] || update["row"]
            changes = update.reject do |key, _|
              %i[index row].include?(key) || %w[index row].include?(key.to_s)
            end
            [index, changes]
          else
            [update[0], update[1]]
          end
        end
      when Hash
        updates.map { |index, changes| [index, changes] }
      else
        raise ArgumentError, "Corrections must be an array of row updates or a hash of index => changes"
      end
    end

    def sync_trackers(indices)
      @trackers.each_value do |group|
        group.sync!(indices)
      end
    end
  end
end
