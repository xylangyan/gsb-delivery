# frozen_string_literal: true

module InspectionReport
  module Dimension
    X = "x"
    Y = "y"
    MILEAGE = "mileage"
    HEIGHT = "height"

    ALL = [X, Y, MILEAGE, HEIGHT].freeze

    LABELS = {
      X => "平面X",
      Y => "平面Y",
      MILEAGE => "沿轨里程",
      HEIGHT => "离地高度"
    }.freeze

    WORK_ORDER_PLANE = "plane"
    WORK_ORDER_TRACK = "track"
    WORK_ORDER_FULL = "full"

    WORK_ORDER_LABELS = {
      WORK_ORDER_PLANE => "平面工单",
      WORK_ORDER_TRACK => "沿轨工单",
      WORK_ORDER_FULL => "完整工单"
    }.freeze

    WORK_ORDER_DIMENSIONS = {
      WORK_ORDER_PLANE => [X, Y].freeze,
      WORK_ORDER_TRACK => [X, Y, MILEAGE].freeze,
      WORK_ORDER_FULL => [X, Y, MILEAGE, HEIGHT].freeze
    }.freeze

    STATUS_PASS = "pass"
    STATUS_PENDING = "pending"
    STATUS_RETURNED = "returned"

    STATUS_LABELS = {
      STATUS_PASS => "通过",
      STATUS_PENDING => "待核",
      STATUS_RETURNED => "退回"
    }.freeze

    def self.required_dimensions(work_order)
      WORK_ORDER_DIMENSIONS.fetch(work_order.to_s) do
        raise ArgumentError, "未知工单类型: #{work_order.inspect}（应为 plane/track/full）"
      end
    end

    def self.label(dimension)
      LABELS.fetch(dimension, dimension.to_s)
    end

    def self.work_order_label(work_order)
      WORK_ORDER_LABELS.fetch(work_order.to_s, work_order.to_s)
    end

    def self.status_label(status)
      STATUS_LABELS.fetch(status.to_s, status.to_s)
    end
  end
end
