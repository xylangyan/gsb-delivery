# Transform whose close yields a fixed list of tail (balance) rows. It counts
# how many times close ran so tests can assert tail rows are produced once.
class ManagedCloseYieldingTransform
  attr_reader :close_calls

  def initialize(tail_rows, lifecycle)
    @tail_rows = tail_rows
    @lifecycle = lifecycle
    @close_calls = 0
  end

  def process(row)
    row
  end

  def close
    @close_calls += 1
    @lifecycle << :transform_close
    @tail_rows.each { |row| yield row }
  end
end
