# frozen_string_literal: true

require_relative 'lib/short_bibliography'

if $PROGRAM_NAME == __FILE__
  exit ShortBibliography.cli(ARGV)
end
