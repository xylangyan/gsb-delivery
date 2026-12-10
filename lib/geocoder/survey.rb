require "geocoder/calculations"
require "geocoder/survey/device"
require "geocoder/survey/origin"
require "geocoder/survey/receipt"
require "geocoder/survey/journal"
require "geocoder/survey/origin_registry"
require "geocoder/survey/route"
require "geocoder/survey/bearing_office"
require "geocoder/survey/frozen_ledger"
require "geocoder/survey/leg_evidence"
require "geocoder/survey/witness"
require "geocoder/survey/solution"
require "geocoder/survey/audit"
require "geocoder/survey/correction"
require "geocoder/survey/dossier"

module Geocoder
  # Replayable inventory ("盘点") tools for coastal survey receipts.
  #
  # A survey dossier records legs of a trip as receipts whose only direction
  # information is an eight-way compass point. Each displayed chart coordinate
  # may have several candidate origin registrations, and each device generation
  # reduces bearings with its own calibration (:linear or :spherical). The
  # classes in this module replay the whole trip locally, without any network
  # access, and report which candidates can jointly hold under one device,
  # which cannot (with a concrete witness), and how later place corrections
  # change the picture.
  module Survey
    OCTANTS = Geocoder::Calculations::COMPASS_POINTS

    class SurveyError < StandardError; end
    class UnknownDeviceError < SurveyError; end
    class UnknownPlaceError < SurveyError; end
    class UnknownOriginError < SurveyError; end
    class MissingLedgerEntryError < SurveyError; end
    class DisplayMismatchError < SurveyError; end
  end
end
