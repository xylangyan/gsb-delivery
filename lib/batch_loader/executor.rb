# frozen_string_literal: true

class BatchLoader
  class Executor
    NAMESPACE = :batch_loader

    def self.ensure_current
      Thread.current[NAMESPACE] ||= new
    end

    def self.current
      Thread.current[NAMESPACE]
    end

    def self.clear_current
      Thread.current[NAMESPACE] = nil
    end

    attr_reader :items_by_block, :loaded_values_by_block

    def initialize
      @items_by_block = Hash.new { |hash, key| hash[key] = Set.new }
      @loaded_values_by_block = Hash.new { |hash, key| hash[key] = {} }
    end

    def value_loaded?(block_key, item)
      loaded_values_by_block[block_key].key?(item)
    end

    def loaded_value(block_key, item)
      loaded_values_by_block[block_key][item]
    end

    def unload_value(block_key, item)
      loaded_values_by_block[block_key].delete(item)
    end

    def readd_item(block_key, item)
      items_by_block[block_key] << item
    end

    def items_loaded?(block_key, items)
      store = loaded_values_by_block[block_key]
      items.all? { |item| store.key?(item) }
    end
  end
end
