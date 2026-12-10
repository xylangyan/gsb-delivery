# frozen_string_literal: true

# The limit config station (限值配置站): publishes one approved
# correction to every site at once, keeping shared limits on one
# source and never showing a half update as officially effective.
module ConfigStation
end

require_relative "config_station/errors"
require_relative "config_station/plain_data"
require_relative "config_station/volume"
require_relative "config_station/sign_off"
require_relative "config_station/plan"
require_relative "config_station/planner"
require_relative "config_station/receipt"
require_relative "config_station/site"
require_relative "config_station/station"
