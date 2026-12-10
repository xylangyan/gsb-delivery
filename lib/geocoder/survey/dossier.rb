require "json"

module Geocoder
  module Survey
    # A self-contained, replayable survey archive. Loads the original
    # receipts, registrations and frozen ledger from a JSON document, runs the
    # audit entirely on this machine, and keeps every report (native results,
    # full witness and the pre-correction report) so later corrections can be
    # compared against what was on file before them.
    class Dossier
      attr_reader :id, :devices, :registry, :journals, :route, :ledger,
                  :corrections, :reports

      def self.load_file(path)
        build(JSON.parse(File.read(path)))
      end

      def self.build(data)
        devices = (data["devices"] || []).map do |entry|
          Device.new(entry["id"], entry["calibration"].to_sym)
        end
        device_by_id = devices.each_with_object({}) { |device, map| map[device.id] = device }

        registry = OriginRegistry.new(
          (data["origins"] || []).map do |entry|
            Origin.new(
              :id => entry["id"],
              :place_id => entry["place_id"],
              :coordinates => entry["coordinates"],
              :device => device_by_id.fetch(entry["device_id"]),
              :source => entry["source"]
            )
          end
        )

        journals = (data["journals"] || []).map do |entry|
          Journal.new(
            :id => entry["id"],
            :date => entry["date"],
            :receipts => (entry["receipts"] || []).map do |receipt|
              Receipt.new(
                :id => receipt["id"],
                :journal_id => entry["id"],
                :sequence => receipt["sequence"],
                :from_place => receipt["from_place"],
                :to_place => receipt["to_place"],
                :octant => receipt["octant"],
                :back_octant => receipt["back_octant"],
                :recorded_on => receipt["recorded_on"] || entry["date"],
                :note => receipt["note"]
              )
            end
          )
        end

        route = Route.new(:id => data.dig("route", "id") || "route",
                          :legs => data.dig("route", "legs") || [])

        ledger = FrozenLedger.new((data["frozen_ledger"] || []).map { |entry|
          entry.each_with_object({}) { |(key, value), normalized|
            normalized[key.to_sym] = value
          }
        })

        corrections = (data["corrections"] || []).map do |entry|
          Correction.new(
            :id => entry["id"],
            :place_id => entry["place_id"],
            :origin_id => entry["origin_id"],
            :coordinates => entry["coordinates"],
            :device_id => entry["device_id"],
            :source => entry["source"],
            :affected_receipt_ids => entry["affected_receipt_ids"] || []
          )
        end

        new(
          :id => data["id"] || "dossier",
          :devices => devices,
          :registry => registry,
          :journals => journals,
          :route => route,
          :ledger => ledger,
          :corrections => corrections
        )
      end

      def initialize(id:, devices:, registry:, journals:, route:, ledger:,
                     corrections: [], reports: [])
        @id = id.to_s
        @devices = devices
        @registry = registry
        @journals = journals
        @route = route
        @ledger = ledger
        @corrections = corrections
        @reports = reports
      end

      # Replay the whole trip locally and retain the report as the native
      # result on file.
      def audit!(label = "native")
        report = Audit.new(
          :devices => @devices,
          :journals => @journals,
          :registry => @registry,
          :route => @route,
          :ledger => @ledger
        ).run
        keep(label, report)
        report
      end

      # Apply a later place correction, returning a new dossier. The current
      # dossier (and its pre-correction report) is left untouched.
      def apply_correction(correction)
        device = @devices.find { |candidate| candidate.id == correction.device_id } ||
          raise(UnknownDeviceError, "correction #{correction.id} names unknown device #{correction.device_id}")

        corrected_registry = clone_registry
        corrected_registry.add(
          Origin.new(
            :id => correction.origin_id,
            :place_id => correction.place_id,
            :coordinates => correction.coordinates,
            :device => device,
            :source => correction.source
          )
        )

        self.class.new(
          :id => "#{@id}##{correction.id}",
          :devices => @devices,
          :registry => corrected_registry,
          :journals => @journals,
          :route => @route,
          :ledger => @ledger,
          :corrections => @corrections + [correction],
          :reports => @reports.dup
        )
      end

      # Reopen one receipt's confirmed explanation and re-reduce it under the
      # same device calibration, proving the bearing and geographic source.
      def reopen(device_id, from_origin_id, to_origin_id)
        device = @devices.find { |candidate| candidate.id == device_id } ||
          raise(UnknownDeviceError, device_id)
        Audit.new(
          :devices => @devices,
          :journals => @journals,
          :registry => @registry,
          :route => @route,
          :ledger => @ledger
        ).reopen(device, from_origin_id, to_origin_id)
      end

      def report(label)
        found = @reports.find { |entry| entry[:label] == label }
        found && found[:report]
      end

      def to_h
        {
          :id => @id,
          :corrections => @corrections.map(&:to_h),
          :reports => @reports.map { |entry|
            { :label => entry[:label], :report => entry[:report].to_h }
          }
        }
      end

      def save_json(path)
        File.write(path, JSON.pretty_generate(to_h))
        path
      end

      private

      def keep(label, report)
        @reports.reject! { |entry| entry[:label] == label }
        @reports << { :label => label, :report => report }
      end

      def clone_registry
        OriginRegistry.new(@registry.all)
      end
    end
  end
end
