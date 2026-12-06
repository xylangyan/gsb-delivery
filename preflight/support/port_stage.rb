# frozen_string_literal: true

# Controllable synthetic pipeline stage for the Open3 release preflight.
#
#   ruby port_stage.rb ROLE
#
# ROLE is one of fetch (取料), align (整列) or pack (封包).
#
# Behaviour, chosen so the preflight can verify real byte routing:
#   * writes one unique diagnostic byte string to stderr for this stage;
#   * writes a unique stdout port marker, then (for fetch) the fixed raw
#     material, then all bytes read from stdin (the upstream pipeline body),
#     then a unique stdout end marker.
#
# Because stdin is passed through, a diagnostic redirected onto this stage's
# own stdout port propagates downstream and shows up in the final product.
# The script only uses the standard library and the shared marker contract.

require_relative "markers"

role = ARGV[0].to_s
Open3::Preflight::PortMarkers::STAGES.fetch(role) do
  warn "port_stage: unknown role #{role.inspect} (expected one of " \
       "#{Open3::Preflight::PortMarkers::ROLES.join(", ")})"
  exit 2
end

$stderr.binmode
$stdout.binmode
$stderr.sync = true
$stdout.sync = true

$stderr.write(Open3::Preflight::PortMarkers.diagnostic_bytes(role))

input = $stdin.read

$stdout.write(Open3::Preflight::PortMarkers.stdout_port_line(role))
if role == "fetch"
  $stdout.write(Open3::Preflight::PortMarkers::STAGES["fetch"][:material] + "\n")
end
$stdout.write(input)
$stdout.write(Open3::Preflight::PortMarkers.stdout_end_line(role))

exit 0
