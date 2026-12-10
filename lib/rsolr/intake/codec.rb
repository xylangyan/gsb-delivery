# frozen_string_literal: true

require 'uri'
require 'digest'
require_relative '../uri'

module RSolr
  module Intake
    # Wire codec for the intake desk.
    #
    # The receiving machine reads two byte channels:
    #   * the address  - the encoded query string of the request target
    #   * the body     - the encoded application/x-www-form-urlencoded payload
    #
    # Both channels use the exact same form encoding as RSolr's request builder
    # (`RSolr::Uri.params_to_solr` -> `URI.encode_www_form`): spaces become
    # `+`, UTF-8 bytes are percent-encoded (so Chinese characters survive),
    # and repeated keys keep their pair order and multiplicity.
    #
    # A ticket is an ordered stream of `[key, value]` occurrences.  The desk
    # splits that stream at one boundary: the prefix goes to the address and
    # the suffix to the body.  Because the split is a prefix/suffix split, the
    # receiver reconstructs the original stream exactly as
    # `decoded(address) + decoded(body)` - every original value, every
    # duplicate count and the original order are recoverable from the bytes
    # actually received.
    module Codec
      module_function

      # Encode an ordered array of `[key, value]` pairs into a form/query
      # string using RSolr's own encoder.
      def encode(pairs)
        RSolr::Uri.params_to_solr(pairs.map { |key, value| [key.to_s, value.to_s] })
      end

      # Decode an actual received query/body string back into ordered pairs.
      def decode(wire)
        return [] if wire.nil? || wire.empty?

        URI.decode_www_form(wire)
      end

      # Number of bytes the receiving machine actually reads on a channel.
      def wire_bytes(wire)
        wire.to_s.bytesize
      end

      def pairs_bytes(pairs)
        wire_bytes(encode(pairs))
      end

      # Canonical, identity-only serialization of the original query values
      # (raw values, not percent-encoded) used for request fingerprints.
      def canonical(pairs)
        pairs.map { |key, value| "#{key}=#{value}" }.join('&')
      end

      def fingerprint(*parts)
        Digest::SHA256.hexdigest(parts.join("\x1f"))
      end

      # Count occurrences of every key in an ordered pair stream, preserving
      # first-seen key order.
      def key_counts(pairs)
        counts = {}
        pairs.each { |key, _| counts[key] = (counts[key] || 0) + 1 }
        counts
      end

      # Recursively convert hash keys to strings so serialized artifacts and
      # in-memory report consumers share one JSON-style shape.
      def deep_stringify(object)
        case object
        when Hash
          object.to_h { |key, value| [key.to_s, deep_stringify(value)] }
        when Array
          object.map { |value| deep_stringify(value) }
        else
          object
        end
      end
    end
  end
end
