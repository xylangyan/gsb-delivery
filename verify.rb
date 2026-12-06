#!/usr/bin/env ruby
# frozen_string_literal: true

# One-command acceptance entry point for the GSB1109-PERSONAL-60100
# cookie handoff / multi-shift audit solution.
#
#   ruby verify.rb            # full verify against fixtures/gsb-handoff
#   ruby verify.rb build      # regenerate the synthetic fixture package
#   ruby verify.rb solve     # print the cheapest legal supplement
#
require 'pathname'
root_dir = Pathname.new(__dir__).realpath
lib_dir = root_dir.join('lib').to_s
$LOAD_PATH.unshift(lib_dir) unless $LOAD_PATH.include?(lib_dir)
require File.join(lib_dir, 'gsb_handoff', 'gem_bootstrap')
GsbHandoff::GemBootstrap.ensure!
require root_dir.join('lib', 'gsb_handoff').to_s

command = ARGV.shift || 'verify'
case command
when 'verify'
  exit GsbHandoff::Cli.run(['verify', *ARGV])
when 'build'
  exit GsbHandoff::Cli.run(['build', *ARGV])
when 'solve'
  exit GsbHandoff::Cli.run(['solve', *ARGV])
when 'replay'
  exit GsbHandoff::Cli.run(['replay', *ARGV])
when 'legacy'
  exit GsbHandoff::Cli.run(['legacy', *ARGV])
when 'diagnose'
  exit GsbHandoff::Cli.run(['diagnose', *ARGV])
else
  abort "unknown verify.rb command: #{command}"
end
