# frozen: utf-8
#
# Local positioning double ("本地定位替身") for the offline regression.
#
# It sits at the same boundary the repository's own test/test_helper.rb uses:
# Geocoder::Lookup::Base#make_api_request.  The REAL lookup classes
# (Geocoder::Lookup::Nominatim / Photon) still build the real request URL via
# query_url/query_url_params, so the recorded provider, query text, coordinates,
# language and countrycodes are exactly what the frozen gem would send over the
# wire.  Only the HTTP transport is replaced by scripted JSON responses that
# the real result parsers turn into Geocoder::Result objects.

require 'json'
require 'uri'

require_relative 'offline_runtime'

module GsbRegression
  module Double
    # Response object accepted by Geocoder::Lookup::Base#fetch_raw_data
    # (only #body, #code and #[] headers are used).
    HttpResponse = Struct.new(:body, :code) do
      def [](_header)
        nil
      end
    end

    # One recorded outbound query.
    Call = Struct.new(
      :index, :scenario, :step, :provider, :lookup_name, :direction,
      :url, :params, :query, :coordinates,
      :script_marker, :script_matched, :script_result_count,
      keyword_init: true
    ) do
      def to_h
        super
      end
    end

    Request = Struct.new(
      :provider, :lookup_name, :direction, :url, :params, :query, :coordinates,
      keyword_init: true
    )

    Outcome = Struct.new(:marker, :matched, :body, :result_count, keyword_init: true) do
      def self.empty(marker = 'EMPTY')
        new(
          marker: marker,
          matched: false,
          result_count: 0,
          body: { 'type' => 'FeatureCollection', 'features' => [] }
        )
      end
    end

    class ScriptedDouble
      attr_reader :calls

      # responder: callable(Request) -> Outcome (or nil for an empty default).
      def initialize(responder)
        @responder = responder
        @calls = []
        @sequence = 0
      end

      # Invoked by the installed make_api_request override.
      def serve(lookup, query, scenario:, step:)
        url = lookup.query_url(query)
        params = URI.decode_www_form(URI.parse(url).query).each_with_object({}) do |(key, value), hash|
          hash[key] = value
        end

        request = Request.new(
          provider: lookup.handle,
          lookup_name: lookup.name,
          direction: query.reverse_geocode? ? :reverse : :forward,
          url: url,
          params: params,
          query: query.text,
          coordinates: query.coordinates
        )

        outcome = @responder.call(request) || Outcome.empty
        @sequence += 1
        @calls << Call.new(
          index: @sequence,
          scenario: scenario,
          step: step,
          provider: request.provider,
          lookup_name: request.lookup_name,
          direction: request.direction,
          url: url,
          params: params,
          query: request.query,
          coordinates: request.coordinates,
          script_marker: outcome.marker,
          script_matched: outcome.matched,
          script_result_count: outcome.result_count
        )

        HttpResponse.new(JSON.generate(outcome.body), '200')
      end
    end

    # Minimal process-global context so the single installed hook knows which
    # scenario/step and which double are active.  The suite is sequential.
    module RuntimeContext
      @current_double = nil
      @current_scenario = nil
      @current_step = nil

      def self.current_double
        @current_double
      end

      def self.current_double=(double)
        @current_double = double
      end

      def self.current_scenario
        @current_scenario
      end

      def self.current_scenario=(scenario)
        @current_scenario = scenario
      end

      def self.current_step
        @current_step
      end

      def self.current_step=(step)
        @current_step = step
      end
    end

    HookInstalled = false

    def self.install_http_hook!
      return if @hook_installed

      Geocoder::Lookup::Base.class_eval do
        private

        define_method(:make_api_request) do |query|
          context = GsbRegression::Double::RuntimeContext
          context.current_double.serve(
            self,
            query,
            scenario: context.current_scenario,
            step: context.current_step
          )
        end
      end

      @hook_installed = true
    end

    # ---- Scripted payloads -------------------------------------------------

    ADDRESS_TEXT = '松路 10 号'

    def self.nominatim_forward_payload(marker, lat, lon, display_name, country_code, country)
      [
        {
          'lat' => format('%.0f', lat),
          'lon' => format('%.0f', lon),
          'marker' => marker,
          'display_name' => display_name,
          'type' => 'house',
          'address' => {
            'road' => '松路',
            'house_number' => '10',
            'country_code' => country_code,
            'country' => country
          }
        }
      ]
    end

    def self.photon_reverse_r_en_payload
      # The brief's double answer is the marker/address "R-EN" itself; keeping
      # only `name` makes the real Photon result mapper expose address == R-EN.
      {
        'type' => 'FeatureCollection',
        'features' => [
          {
            'type' => 'Feature',
            'geometry' => { 'type' => 'Point', 'coordinates' => [120.0, 30.0] },
            'properties' => {
              'name' => 'R-EN',
              'marker' => 'R-EN',
              'osm_type' => 'N',
              'osm_id' => 1
            }
          }
        ]
      }
    end

    def self.empty_photon_payload(marker = 'R-EN-EMPTY')
      {
        'type' => 'FeatureCollection',
        'features' => [],
        'marker' => marker
      }
    end

    # The narrative responder shared by every scenario.  Each scenario gets a
    # fresh ScriptedDouble (and therefore fresh per-route call counters), so
    # the audit's "first reverse -> R-EN, second reverse -> empty" script is
    # replayed independently for the twin scenarios.
    def self.narrative_responder
      photon_en_reverse_hits = 0

      lambda do |request|
        params = request.params

        case [request.provider, request.direction]
        when [:nominatim, :forward]
          if params['q'] == ADDRESS_TEXT &&
             params['accept-language'] == 'zh' &&
             params['countrycodes'] == 'cn'
            Outcome.new(
              marker: 'N-CN', matched: true, result_count: 1,
              body: nominatim_forward_payload(
                'N-CN', 31, 121,
                '松路 10 号, 上海市, 中国', 'cn', '中国'
              )
            )
          elsif params['q'] == ADDRESS_TEXT &&
                params['accept-language'] == 'ja' &&
                params['countrycodes'] == 'jp'
            Outcome.new(
              marker: 'N-JP', matched: true, result_count: 1,
              body: nominatim_forward_payload(
                'N-JP', 35, 139,
                '松路 10 号, 東京都, 日本', 'jp', '日本'
              )
            )
          else
            Outcome.empty("UNMATCHED-NOMINATIM-FORWARD-#{params['accept-language']}-#{params['countrycodes']}")
          end

        when [:photon, :reverse]
          if params['lang'] == 'en' &&
             params['lat'].to_f == 30.0 &&
             params['lon'].to_f == 120.0
            photon_en_reverse_hits += 1
            if photon_en_reverse_hits == 1
              Outcome.new(
                marker: 'R-EN', matched: true, result_count: 1,
                body: photon_reverse_r_en_payload
              )
            else
              Outcome.new(
                marker: 'EMPTY-AFTER-R-EN', matched: true, result_count: 0,
                body: empty_photon_payload
              )
            end
          else
            Outcome.empty("UNMATCHED-PHOTON-REVERSE-#{params['lat']},#{params['lon']}")
          end

        # Contaminated routes observed when the frozen shared options hash lets
        # one declaration overwrite another's provider/coordinate bindings.
        when [:photon, :forward]
          Outcome.empty("UNMATCHED-PHOTON-FORWARD-#{params['lang']}-#{params['q']}")
        when [:nominatim, :reverse]
          Outcome.empty("UNMATCHED-NOMINATIM-REVERSE-#{params['lat']},#{params['lon']}")
        else
          Outcome.empty("UNSCRIPTED-#{request.provider}-#{request.direction}")
        end
      end
    end
  end
end
