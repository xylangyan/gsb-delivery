require 'rexml/document'
require 'rexml/xpath'

module OAI
  # Reconstructs a current catalogue from archived OAI-PMH responses.
  #
  # An archive is fed to a {OAI::Catalog::Ledger} as a sequence of manifests.
  # Each manifest describes response pages (repository, setSpec,
  # metadataPrefix, publication generation, full/partial scope, and the
  # resumptionToken values that connect them) and signed attestations
  # ("page tags") that revoke a response and name its replacement.
  #
  # The ledger is deliberately separate from the harvesting client: the client
  # performs requests, while this module reasons about responses that have
  # already been written to disk.
  module Catalog
    class Error < StandardError; end
    class PageError < Error; end
    class AttestationError < Error; end
  end
end

require_relative 'catalog/page'
require_relative 'catalog/attestation'
require_relative 'catalog/ledger'
