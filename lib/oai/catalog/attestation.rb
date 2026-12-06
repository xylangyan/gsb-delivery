require 'time'

module OAI
  module Catalog
    # A signed page tag (来页签) that accompanies an archived response.
    #
    # * a tag with `revoked: true` withdraws exactly one earlier response and
    #   may name the response that validly replaces it;
    # * a tag with `valid: true` confirms the tagged page is an effective
    #   response;
    # * a tag whose `replacement` names a page marks that page as valid without
    #   necessarily revoking a sibling.
    #
    # Tags target a page by id, digest, or (only when unambiguous) token.
    class Attestation
      attr_reader :attestation_id, :page, :token, :digest, :revoked,
                  :replacement, :valid, :signed_by, :received_at, :note

      def initialize(attestation_id:, page: nil, token: nil, digest: nil,
                     revoked: false, replacement: nil, valid: false,
                     signed_by: nil, received_at: nil, note: nil)
        if page.nil? && token.nil? && digest.nil?
          raise AttestationError, 'attestation must identify a page, digest, or token'
        end
        if !revoked && !valid && replacement.nil?
          raise AttestationError, 'attestation must revoke, confirm, or name a replacement'
        end
        @attestation_id = attestation_id
        @page = page
        @token = token
        @digest = digest
        @revoked = revoked
        @replacement = replacement
        @valid = valid
        @signed_by = signed_by
        @received_at = received_at
        @note = note
      end

      def self.from_manifest(entry)
        entry = entry.each_with_object({}) { |(k, v), h| h[k.to_s.downcase.to_sym] = v }
        attestation_id = entry[:id] || entry[:attestation_id]
        target = entry[:page] || entry[:page_id] || entry[:target]
        token = entry[:token] || entry[:request_token]
        digest = entry[:digest]
        digest = digest.to_s.strip.downcase unless digest.nil?

        new(
          attestation_id: attestation_id || "tag:#{target || token || digest}",
          page: target && target.to_s,
          token: token && token.to_s,
          digest: digest,
          revoked: !!entry[:revoked],
          replacement: entry[:replacement] && entry[:replacement].to_s,
          valid: !!entry[:valid],
          signed_by: entry[:signed_by] && entry[:signed_by].to_s,
          received_at: entry[:received_at],
          note: entry[:note]
        )
      end

      def revoked?
        @revoked
      end

      def confirms?
        @valid
      end

      def marks_replacement?
        !@replacement.nil?
      end

      def received_time
        return nil unless received_at
        Time.iso8601(received_at.to_s)
      rescue ArgumentError
        nil
      end
    end
  end
end
