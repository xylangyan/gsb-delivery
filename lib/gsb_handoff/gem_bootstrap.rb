# frozen_string_literal: true

module GsbHandoff
  # Makes the task-local bundled gems (`.gems/ruby/4.0.0`, containing
  # domain_name and test-unit) visible when the harness GEM_HOME is not
  # already configured.  It is a no-op when the dependencies already
  # load.
  module GemBootstrap
    def self.ensure!
      require 'domain_name'
    rescue LoadError
      workspace = File.expand_path('../..', __dir__)
      gem_home = File.join(workspace, '.gems', 'ruby', '4.0.0')
      return unless Dir.exist?(gem_home)

      if defined?(Gem) && Gem.respond_to?(:paths=)
        Gem.paths = { 'GEM_HOME' => gem_home, 'GEM_PATH' => gem_home }
      else
        ENV['GEM_HOME'] = gem_home
        ENV['GEM_PATH'] = gem_home
      end
      require 'domain_name'
    end
  end
end
