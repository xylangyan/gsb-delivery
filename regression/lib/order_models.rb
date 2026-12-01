# frozen: utf-8
#
# The store's order-model declarations, transcribed exactly from the upgrade
# brief.  These are the "original declarations" the regression derives its
# expectations from; the harness never reads Geocoder's merged options to decide
# what *should* happen (that is the code under test).
#
# Hierarchy
# ---------
#   ActiveRecord::Base (offline shim)
#   └─ StorePickupOrder            父类/旧订单模型：完整正查声明
#      ├─ AuditReviewOrder         审核子类：只声明反查（应继承父类正查）
#      └─ JapanPickupOrder         兄弟子类：重新给出完整正查声明（日文/JP）
#
#   BidirectionalForwardFirstOrder   同类双向：先正查、后反查
#   BidirectionalReverseFirstOrder   同类双向：先反查、后正查
#
# Every callback records the received results and exactly which columns it
# writes.  The callbacks intentionally write ONLY the columns their
# declaration owns (forward -> pickup_lat/pickup_lon; reverse ->
# review_address), matching the brief.

require_relative 'offline_runtime'

module GsbRegression
  module OrderModels
    ADDRESS_TEXT     = '松路 10 号'.freeze
    PICKUP_INITIAL  = [22, 113].freeze
    REVIEW_INITIAL  = '旧审核地址'.freeze
    VERIFY_INITIAL  = [30, 120].freeze

    def self.marker_of(result)
      return nil if result.nil?
      data = result.data rescue nil
      return nil unless data.is_a?(Hash)
      data['marker'] || (data['properties'].is_a?(Hash) && data['properties']['marker'])
    end

    # External address string the audit callback persists.  The local Photon
    # double tags its scripted answer as the feature name/marker ("R-EN"); the
    # real Photon result mapper otherwise joins city/postcode/country with
    # empty slots for a minimal fixture.  Prefer the provider's place label
    # when present, then the conventional formatted address.
    def self.external_address(result)
      return nil if result.nil?
      if result.respond_to?(:name)
        name = result.name
        return name unless name.nil? || name.to_s.empty?
      end
      result.address
    end

    def self.callback_event(direction, results, writes)
      result = results&.first
      {
        direction: direction,
        result_count: results.size,
        marker: marker_of(result),
        first_name: result&.respond_to?(:name) ? result.name : nil,
        first_latitude: result&.latitude,
        first_longitude: result&.longitude,
        first_address: result&.address,
        writes: writes
      }
    end
  end
end

# ---------------------------------------------------------------------------
# 父类：门店旧订单模型。正查揽收地址 input_address；经纬度列明确声明为
# pickup_lat / pickup_lon；Nominatim 中文 + countrycodes=cn；回调只写揽收两列。
# ---------------------------------------------------------------------------
class StorePickupOrder < ActiveRecord::Base
  geocoded_by :input_address,
              latitude: :pickup_lat,
              longitude: :pickup_lon,
              lookup: :nominatim,
              language: 'zh',
              params: { countrycodes: 'cn' } do |order, results|
    result = results.first
    if result && !result.latitude.nil? && !result.longitude.nil?
      order.pickup_lat = result.latitude
      order.pickup_lon = result.longitude
    end
    order.gsb_events << GsbRegression::OrderModels.callback_event(
      :forward_pickup_cn, results,
      { pickup_lat: order.pickup_lat, pickup_lon: order.pickup_lon }
    )
  end

  def initialize
    super()
    write_attribute(:input_address, GsbRegression::OrderModels::ADDRESS_TEXT)
    write_attribute(:pickup_lat, GsbRegression::OrderModels::PICKUP_INITIAL[0])
    write_attribute(:pickup_lon, GsbRegression::OrderModels::PICKUP_INITIAL[1])
    write_attribute(:review_address, GsbRegression::OrderModels::REVIEW_INITIAL)
  end
end

# ---------------------------------------------------------------------------
# 审核子类：只声明反查。人工确认坐标 verify_lat/verify_lon 已填 (30,120)；
# 英文 Photon；回调只写 review_address。正查声明应从父类继承。
# ---------------------------------------------------------------------------
class AuditReviewOrder < StorePickupOrder
  reverse_geocoded_by :verify_lat, :verify_lon,
                      address: :review_address,
                      lookup: :photon,
                      language: 'en' do |review, results|
    result = results.first
    address = GsbRegression::OrderModels.external_address(result)
    if address && !address.nil?
      review.review_address = address
    end
    review.gsb_events << GsbRegression::OrderModels.callback_event(
      :reverse_review_en, results,
      { review_address: review.review_address }
    )
  end

  def initialize
    super()
    write_attribute(:verify_lat, GsbRegression::OrderModels::VERIFY_INITIAL[0])
    write_attribute(:verify_lon, GsbRegression::OrderModels::VERIFY_INITIAL[1])
  end
end

# ---------------------------------------------------------------------------
# 兄弟子类：重新给出完整正查声明。同样读 input_address，纬度/经度列仍是
# pickup_lat/pickup_lon，回调仅写这两列；改用日文 Nominatim + countrycodes=jp。
# ---------------------------------------------------------------------------
class JapanPickupOrder < StorePickupOrder
  geocoded_by :input_address,
              latitude: :pickup_lat,
              longitude: :pickup_lon,
              lookup: :nominatim,
              language: 'ja',
              params: { countrycodes: 'jp' } do |order, results|
    result = results.first
    if result && !result.latitude.nil? && !result.longitude.nil?
      order.pickup_lat = result.latitude
      order.pickup_lon = result.longitude
    end
    order.gsb_events << GsbRegression::OrderModels.callback_event(
      :forward_pickup_jp, results,
      { pickup_lat: order.pickup_lat, pickup_lon: order.pickup_lon }
    )
  end
end

# ---------------------------------------------------------------------------
# 同类双向声明 A：先声明正查（CN Nominatim），后声明反查（EN Photon）。
# 字段、参数、操作次序与父类/审核子类的定义完全一致。
# ---------------------------------------------------------------------------
class BidirectionalForwardFirstOrder < ActiveRecord::Base
  geocoded_by :input_address,
              latitude: :pickup_lat,
              longitude: :pickup_lon,
              lookup: :nominatim,
              language: 'zh',
              params: { countrycodes: 'cn' } do |order, results|
    result = results.first
    if result && !result.latitude.nil? && !result.longitude.nil?
      order.pickup_lat = result.latitude
      order.pickup_lon = result.longitude
    end
    order.gsb_events << GsbRegression::OrderModels.callback_event(
      :forward_pickup_cn, results,
      { pickup_lat: order.pickup_lat, pickup_lon: order.pickup_lon }
    )
  end

  reverse_geocoded_by :verify_lat, :verify_lon,
                      address: :review_address,
                      lookup: :photon,
                      language: 'en' do |review, results|
    result = results.first
    address = GsbRegression::OrderModels.external_address(result)
    if address && !address.nil?
      review.review_address = address
    end
    review.gsb_events << GsbRegression::OrderModels.callback_event(
      :reverse_review_en, results,
      { review_address: review.review_address }
    )
  end

  def initialize
    super()
    write_attribute(:input_address, GsbRegression::OrderModels::ADDRESS_TEXT)
    write_attribute(:pickup_lat, GsbRegression::OrderModels::PICKUP_INITIAL[0])
    write_attribute(:pickup_lon, GsbRegression::OrderModels::PICKUP_INITIAL[1])
    write_attribute(:review_address, GsbRegression::OrderModels::REVIEW_INITIAL)
    write_attribute(:verify_lat, GsbRegression::OrderModels::VERIFY_INITIAL[0])
    write_attribute(:verify_lon, GsbRegression::OrderModels::VERIFY_INITIAL[1])
  end
end

# ---------------------------------------------------------------------------
# 同类双向声明 B：先声明反查（EN Photon），后声明正查（CN Nominatim）。
# 其余字段、参数、操作次序与 A 完全一致；两份应给相同轨迹。
# ---------------------------------------------------------------------------
class BidirectionalReverseFirstOrder < ActiveRecord::Base
  reverse_geocoded_by :verify_lat, :verify_lon,
                      address: :review_address,
                      lookup: :photon,
                      language: 'en' do |review, results|
    result = results.first
    address = GsbRegression::OrderModels.external_address(result)
    if address && !address.nil?
      review.review_address = address
    end
    review.gsb_events << GsbRegression::OrderModels.callback_event(
      :reverse_review_en, results,
      { review_address: review.review_address }
    )
  end

  geocoded_by :input_address,
              latitude: :pickup_lat,
              longitude: :pickup_lon,
              lookup: :nominatim,
              language: 'zh',
              params: { countrycodes: 'cn' } do |order, results|
    result = results.first
    if result && !result.latitude.nil? && !result.longitude.nil?
      order.pickup_lat = result.latitude
      order.pickup_lon = result.longitude
    end
    order.gsb_events << GsbRegression::OrderModels.callback_event(
      :forward_pickup_cn, results,
      { pickup_lat: order.pickup_lat, pickup_lon: order.pickup_lon }
    )
  end

  def initialize
    super()
    write_attribute(:input_address, GsbRegression::OrderModels::ADDRESS_TEXT)
    write_attribute(:pickup_lat, GsbRegression::OrderModels::PICKUP_INITIAL[0])
    write_attribute(:pickup_lon, GsbRegression::OrderModels::PICKUP_INITIAL[1])
    write_attribute(:review_address, GsbRegression::OrderModels::REVIEW_INITIAL)
    write_attribute(:verify_lat, GsbRegression::OrderModels::VERIFY_INITIAL[0])
    write_attribute(:verify_lon, GsbRegression::OrderModels::VERIFY_INITIAL[1])
  end
end
