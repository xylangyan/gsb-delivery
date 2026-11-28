# frozen_string_literal: true

require_relative "cadastral/util"
require_relative "cadastral/source_ref"
require_relative "cadastral/material"
require_relative "cadastral/material_status"
require_relative "cadastral/record"
require_relative "cadastral/publication"
require_relative "cadastral/engine"
require_relative "cadastral/query"
require_relative "cadastral/lineage"

module RGeo
  module GeoJSON
    # Read-only cadastral handover queries over RGeo GeoJSON publications.
    #
    # Publications may contain legacy GeometryCollection parcels or one Feature
    # per area. Handover materials are replayed by receipt sequence; each query
    # sees only materials received at or before its receipt cut-off.
    module Cadastral
      module_function

      def handover(publications: [], materials: [], geo_factory: nil)
        Handover.new(publications: publications, materials: materials, geo_factory: geo_factory)
      end

      def load(publications: [], materials: [], geo_factory: nil)
        handover(publications: publications, materials: materials, geo_factory: geo_factory)
      end

      def query(publications: [], materials: [], geo_factory: nil)
        handover(publications: publications, materials: materials, geo_factory: geo_factory)
      end
      alias cadastral_handover handover
      HandoverQuery = Handover
    end
  end
end
