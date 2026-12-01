#!/usr/bin/env ruby
# frozen_string_literal: true

# Real-Config resolution probe for GSB1109-PERSONAL-43889.
#
# Runs the stock ruby-hocon parse -> resolve entry point (no monkeypatches;
# ConfigResolveOptions.defaults keeps the original rules, including ambient
# environment substitution). Each invocation is a fresh process so the gem's
# one-time ENV snapshot sees the exact scenario environment prepared by the
# optimizer parent.
#
# Usage: resolve_probe.rb <root.conf> <paths-json-array>
# Prints one JSON object to stdout:
#   {"ok":true,"values":{"dotted.path": <unwrapped value>}}
#   {"ok":false,"error":"...","error_class":"..."}

require 'json'
require 'rbconfig'

workspace_lib = File.expand_path('../lib', __dir__)
$LOAD_PATH.unshift(workspace_lib)

require 'hocon/config_factory'
require 'hocon/config_resolve_options'
require 'hocon/config_error'

root_file = ARGV[0]
paths = JSON.parse(ARGV[1] || '[]')

def dig_path(value, dotted_path)
  keys = dotted_path.split('.')
  current = value
  keys.each do |key|
    if current.is_a?(Hash) && current.key?(key)
      current = current[key]
    elsif current.is_a?(Hash) && current.keys.map(&:to_s).include?(key)
      current = current[key.to_s]
    else
      return [:missing, nil]
    end
  end
  [:ok, current]
end

begin
  unless File.file?(root_file)
    raise ArgumentError, "root config not found: #{root_file}"
  end

  config = Hocon::ConfigFactory.parse_file(root_file)
  resolved = config.resolve(Hocon::ConfigResolveOptions.defaults)
  root_map = resolved.root.unwrapped

  values = {}
  paths.each do |path|
    status, value = dig_path(root_map, path)
    values[path] = status == :ok ? value : nil
    values["#{path}#present"] = status == :ok
  end

  puts JSON.generate(ok: true, ruby: RbConfig.ruby, root: root_file, values: values)
rescue StandardError => e
  puts JSON.generate(
    ok: false,
    root: root_file,
    error_class: e.class.name,
    error: e.message,
    backtrace: e.backtrace&.first(8)
  )
  exit 2
end
