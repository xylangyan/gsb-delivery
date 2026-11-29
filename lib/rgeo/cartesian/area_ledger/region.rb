# frozen_string_literal: true

module RGeo
  module Cartesian
    class AreaLedger
      # A simple polygon region used for pending patches. It is deliberately
      # independent of any factory so that it can be compared with points from
      # another layer without coordinate snapping.
      class Region # :nodoc:
        attr_reader :shell, :holes, :area

        def initialize(shell:, holes: [], tolerance: 1e-9)
          @shell = shell
          @holes = holes
          @tolerance = tolerance
          @area = GeometryUtil.signed_area(shell).abs -
            holes.sum { |hole| GeometryUtil.signed_area(hole).abs }
        end

        def contains?(point)
          GeometryUtil.point_in_polygon?(point, @shell, @holes, @tolerance)
        end
      end
    end
  end
end
