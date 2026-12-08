require "active_support/concern"

module Groupdate
  module Relation
    extend ActiveSupport::Concern

    included do
      attr_accessor :groupdate_values
    end

    def calculate(*args, &block)
      # prevent calculate from being called twice
      return super if has_include?(args[1])

      default_value = [:count, :sum].include?(args[0]) ? 0 : nil
      if groupdate_values && Groupdate::Cache.enabled?
        key = Groupdate::Cache.key_for(self, args[0], args[1])
        result = Groupdate::Cache.fetch(key) { super }
        Groupdate.process_result(self, result, default_value: default_value)
      else
        Groupdate.process_result(self, super, default_value: default_value)
      end
    end
  end
end
