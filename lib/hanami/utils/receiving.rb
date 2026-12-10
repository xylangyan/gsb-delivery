# frozen_string_literal: true

require "time"

require "hanami/utils/receiving/errors"
require "hanami/utils/receiving/check_definition"
require "hanami/utils/receiving/recipe"
require "hanami/utils/receiving/check_record"
require "hanami/utils/receiving/approval"
require "hanami/utils/receiving/receipt"
require "hanami/utils/receiving/response"
require "hanami/utils/receiving/service"

module Hanami
  module Utils
    # Actual receiving and on-site inspection service.
    #
    # A receipt owns the checks for one physical item. Accepting, querying and
    # resuming an item always address that same receipt.
    #
    # @since 3.0.2
    module Receiving
      # Builds a service.
      #
      # @return [Hanami::Utils::Receiving::Service]
      def self.service(**options)
        Service.new(**options)
      end
    end
  end
end
