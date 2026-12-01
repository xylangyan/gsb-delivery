# frozen: utf-8
#
# Expected trace plan.  These expectations are derived INDEPENDENTLY from the
# original model declarations given in the upgrade brief (provider, language,
# params, input columns, coordinate columns, callback write scope, scripted
# double answers).  They deliberately do NOT read Geocoder's merged
# `geocoder_options`, because that shared hash is part of what is under test.

module GsbRegression
  module Plan
    ADDRESS_TEXT    = '松路 10 号'.freeze
    PICKUP_INITIAL  = [22, 113].freeze
    REVIEW_INITIAL  = '旧审核地址'.freeze
    VERIFY_INITIAL  = [30, 120].freeze

    CN_MARKER = 'N-CN'.freeze
    JP_MARKER = 'N-JP'.freeze
    EN_MARKER = 'R-EN'.freeze
    EMPTY_MARKER = 'EMPTY-AFTER-R-EN'.freeze

    # Expected outbound query for the parent / audit-inherited / twin forward
    # declaration: Nominatim, Chinese, countrycodes=cn, text 松路 10 号.
    CN_FORWARD_CALL = {
      role: :forward_pickup,
      provider: :nominatim,
      lookup_name: 'Nominatim',
      direction: :forward,
      match_params: { 'accept-language' => 'zh', 'countrycodes' => 'cn' },
      query: ADDRESS_TEXT,
      marker: CN_MARKER,
      coords: [31.0, 121.0],
      writes: { pickup_lat: 31.0, pickup_lon: 121.0 }
    }.freeze

    # Sibling re-declaration: Japanese Nominatim, countrycodes=jp, same text.
    JP_FORWARD_CALL = {
      role: :forward_pickup_jp,
      provider: :nominatim,
      lookup_name: 'Nominatim',
      direction: :forward,
      match_params: { 'accept-language' => 'ja', 'countrycodes' => 'jp' },
      query: ADDRESS_TEXT,
      marker: JP_MARKER,
      coords: [35.0, 139.0],
      writes: { pickup_lat: 35.0, pickup_lon: 139.0 }
    }.freeze

    # Audit / twin reverse declaration: English Photon, coordinates from the
    # manually confirmed verify_lat/verify_lon (30,120), callback -> review_address.
    EN_REVERSE_CALL = {
      role: :reverse_review,
      provider: :photon,
      lookup_name: 'Photon',
      direction: :reverse,
      match_params: { 'lang' => 'en' },
      coords: [30.0, 120.0],
      first_marker: EN_MARKER,
      second_marker: EMPTY_MARKER,
      address_written: EN_MARKER,
      writes: { review_address: EN_MARKER }
    }.freeze

    # Canonical operation order for the audit hierarchy and for both
    # bidirectional twins: forward once, reverse twice (second answer empty).
    CANONICAL_AUDIT_STEPS = [
      { action: :geocode,         call: CN_FORWARD_CALL,    event_direction: :forward_pickup_cn },
      { action: :reverse_geocode, call: EN_REVERSE_CALL,    event_direction: :reverse_review_en, reverse_hit: 1 },
      { action: :reverse_geocode, call: EN_REVERSE_CALL,    event_direction: :reverse_review_en, reverse_hit: 2 }
    ].freeze

    # Final column state required by the brief for the audit order:
    # pickup columns stay (31,121) after the forward and are never touched by
    # the reverse; review_address ends as R-EN (retained through the empty
    # second reverse); verify columns keep (30,120).
    AUDIT_FINAL_SNAPSHOT = {
      input_address: ADDRESS_TEXT,
      pickup_lat: 31.0,
      pickup_lon: 121.0,
      review_address: EN_MARKER,
      verify_lat: 30,
      verify_lon: 120
    }.freeze

    PARENT_FINAL_SNAPSHOT = {
      input_address: ADDRESS_TEXT,
      pickup_lat: 31.0,
      pickup_lon: 121.0,
      review_address: REVIEW_INITIAL,
      verify_lat: nil,
      verify_lon: nil
    }.freeze

    SIBLING_FINAL_SNAPSHOT = {
      input_address: ADDRESS_TEXT,
      pickup_lat: 35.0,
      pickup_lon: 139.0,
      review_address: REVIEW_INITIAL,
      verify_lat: nil,
      verify_lon: nil
    }.freeze

    TWIN_FINAL_SNAPSHOT = AUDIT_FINAL_SNAPSHOT.dup
  end
end
