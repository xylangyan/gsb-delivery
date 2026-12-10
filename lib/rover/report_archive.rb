module Rover
  # Stores reports that were actually issued.
  #
  # Every published report is rebuilt from its row values, so the archive holds
  # independent at-issue values. Later corrections to the source detail or to
  # the live analysis tables never mutate archived reports. Reports can be
  # reopened for reconciliation and persisted to (or restored from) CSV.
  class ReportArchive
    def initialize
      @reports = {}
    end

    def publish(name, dataframe)
      @reports[name.to_s] = snapshot(dataframe)
      self
    end
    alias_method :archive, :publish
    alias_method :[]=, :publish

    def fetch(name)
      @reports[name.to_s] or raise KeyError.new("Missing report: #{name}", receiver: self, key: name)
    end
    alias_method :reopen, :fetch
    alias_method :[], :fetch

    def include?(name)
      @reports.key?(name.to_s)
    end
    alias_method :has_report?, :include?

    def names
      @reports.keys
    end

    def each
      return enum_for(:each) unless block_given?

      @reports.each { |name, report| yield name, report }
    end

    def delete(name)
      @reports.delete(name.to_s)
    end

    def save_csv(name, path)
      require "csv"
      File.write(path, fetch(name).to_csv)
      path
    end

    def load_csv(name, path)
      publish(name, Rover.read_csv(path))
    end

    def snapshot(dataframe)
      unless dataframe.is_a?(DataFrame)
        raise ArgumentError, "Must be a data frame"
      end

      DataFrame.new(dataframe.to_a)
    end

    def clear
      @reports.clear
    end
  end
end
