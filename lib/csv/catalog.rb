# frozen_string_literal: true

require_relative "catalog/congruence"
require_relative "catalog/congruence_set"
require_relative "catalog/condition"
require_relative "catalog/step"
require_relative "catalog/record"
require_relative "catalog/version"
require_relative "catalog/repository"
require_relative "catalog/reader"
require_relative "catalog/symbolic_evaluator"
require_relative "catalog/query"
require_relative "catalog/table"
require_relative "catalog/database"
require_relative "catalog/store"

class CSV
  # A versioned CSV classification catalog.
  #
  #   catalog = CSV::Catalog.new(<<~CSV, pipeline: [...])
  #     id,note
  #     ...
  #   CSV
  #   catalog.latest.count(index: 1)
  #   catalog.latest.find(index: 1)
  #   catalog.insert(...)
  #
  # A plain CSV still uses the normal CSV entry points.
  class Catalog
    class << self
      def new(source = nil, **options)
        Database.new(source, **options)
      end

      def open(source, **options)
        Database.new(source, **options)
      end

      def from_snapshot(snapshot)
        Database.from_snapshot(snapshot)
      end

      def store(path)
        Store.new(path)
      end
    end
  end
end
