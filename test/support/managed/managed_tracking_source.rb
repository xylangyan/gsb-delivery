# Source that records whether it was ever iterated, so tests can prove that a
# failure during destination construction never reaches source iteration.
class ManagedTrackingSource
  attr_reader :rows

  def initialize(rows, counters)
    @rows = rows
    @counters = counters
  end

  def each
    @counters[:source_iterated] += 1
    @rows.each { |row| yield row }
  end
end
