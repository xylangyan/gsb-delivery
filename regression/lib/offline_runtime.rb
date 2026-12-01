# frozen: utf-8
#
# Offline runtime for the GSB1109-PERSONAL-43888 order-model inheritance
# regression.
#
# The pinned GSB bundle (.gsb/Gemfile + .gems) ships only geocoder itself and
# test-unit; there is no ActiveRecord/SQLite.  The geocoder model hooks we are
# exercising (`geocoded_by` / `reverse_geocoded_by`) only need the tiny slice of
# the ActiveRecord::Base surface that the repository's own test/test_helper.rb
# already simulates when no database is configured.  We provide that same
# minimal surface here, then load the *repository's* geocoder and run its real
# Railtie wiring so the code under test is exactly the frozen snapshot in lib/.

require 'json'
require 'uri'

module GsbRegression
  REPO_ROOT = File.expand_path('../..', __dir__)
  REPO_LIB  = File.join(REPO_ROOT, 'lib')

  def self.repo_root
    REPO_ROOT
  end
end

unless $LOAD_PATH.include?(GsbRegression::REPO_LIB)
  $LOAD_PATH.unshift(GsbRegression::REPO_LIB)
end

# Minimal ActiveRecord-compatible base: attribute storage plus the class-level
# `scope` hook that Geocoder::Store::ActiveRecord's `included` callback calls.
module ActiveRecord
  class Base
    attr_accessor :gsb_events

    def initialize
      @gsb_attributes = {}
      @gsb_events = []
    end

    def read_attribute(name)
      @gsb_attributes[name.to_sym]
    end

    def write_attribute(name, value)
      @gsb_attributes[name.to_sym] = value
    end

    def self.scope(_name, _lambda = nil)
      # Scopes are not exercised by the offline geocode/reverse_geocode paths.
    end

    def self.table_name
      'gsb_order_models'
    end

    def self.primary_key
      :id
    end

    # Attribute readers/writers for every declared column
    # (input_address, pickup_lat, pickup_lon, review_address, verify_lat,
    # verify_lon, ...).
    def method_missing(name, *args, &_block)
      if name.to_s.end_with?('=')
        write_attribute(name.to_s[0...-1], args.first)
      else
        read_attribute(name)
      end
    end

    def respond_to_missing?(_name, _include_private = false)
      true
    end
  end
end

require 'geocoder'
require 'geocoder/version'
require 'geocoder/railtie'

# Same wiring the repository test helper uses: extend ActiveRecord::Base with
# Geocoder::Model::ActiveRecord so `geocoded_by` / `reverse_geocoded_by` are
# available as class methods on every model below.
Geocoder::Railtie.insert
