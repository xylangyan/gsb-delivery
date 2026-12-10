# Components used to verify option-table sharing, value timing and
# runtime writes across derived versions of a job.

# Emits the rows stored in an option table.
class TableEmittingSource
  def initialize(options)
    @options = options
  end

  def each
    @options.fetch(:rows).each { |row| yield row }
  end
end

# Captures the option value at instantiation time and never re-reads it,
# modelling a stage that only accepts its original parameter passing.
class InstantiationCapturingTransform
  attr_reader :captured

  def initialize(options)
    @options = options
    @captured = options.fetch(:value)
  end

  def process(row)
    row.merge(captured_at_init: @captured)
  end
end

# Reads the option value for every row, so it observes runtime writes.
class LiveValueTransform
  def initialize(options)
    @options = options
  end

  def process(row)
    row.merge(live_value: @options.fetch(:value))
  end
end

# Mutates an option table while the run is streaming (after every stage
# has been instantiated), then emits its rows.
class RuntimeWritingSource
  def initialize(options, written_value, rows)
    @options = options
    @written_value = written_value
    @rows = rows
  end

  def each
    @options[:value] = @written_value
    @rows.each { |row| yield row }
  end
end

# A transform mutating its input row in place, used to prove receipt
# snapshots cannot be rewritten by later stages.
class InPlaceMutatingTransform
  def process(row)
    row[:mutated] = true
    row
  end
end

# Destination with an explicit close, used to verify close recording.
class CloseableArrayDestination
  attr_reader :written, :closed_count

  def initialize
    @written = []
    @closed_count = 0
  end

  def write(row)
    @written << row
  end

  def close
    @closed_count += 1
  end
end
