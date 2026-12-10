# frozen_string_literal: true

require "multi_json"

module RGeo
  module GeoJSON
    # Small adapter around MultiJson/MultiJSON so this library works with
    # both the legacy and current constant names without emitting
    # deprecation warnings on newer releases.
    module JsonIO
      module_function

      def parse(text)
        if defined?(::MultiJSON) && ::MultiJSON.respond_to?(:parse)
          ::MultiJSON.parse(text)
        else
          ::MultiJson.load(text)
        end
      rescue StandardError => e
        raise RGeo::Error::ParseError, e.message
      end

      def generate(object)
        if defined?(::MultiJSON) && ::MultiJSON.respond_to?(:generate)
          ::MultiJSON.generate(object)
        else
          ::MultiJson.dump(object)
        end
      end
    end
  end
end