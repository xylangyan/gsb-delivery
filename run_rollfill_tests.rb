#!/usr/bin/env ruby
# frozen_string_literal: true

spec_dir = File.expand_path('spec/rollfill', __dir__)
Dir[File.join(spec_dir, '*_spec.rb')].sort.each { |file| require file }

exit(RollfillTest.run ? 0 : 1)
