# frozen_string_literal: true

require "json"
require "fileutils"

module ShiftCheck
	# Small immutable-ish tree helpers for the string-keyed JSON value trees that
	# receipts and registration configs are made of. Fiber storage itself uses
	# symbol keys; the two worlds are bridged explicitly in Replay.
	module Tree
		module_function

		def dig(hash, path)
			current = hash
			path.each do |key|
				return nil unless current.is_a?(Hash)

				current = current[key.to_s]
			end
			current
		end

		def set_path!(hash, path, value)
			raise ArgumentError, "path must not be empty" if path.empty?

			current = hash
			path[0...-1].each do |key|
				key = key.to_s
				current[key] ||= {}
				current = current[key]
			end
			current[path.last.to_s] = value
			value
		end

		# Deep equality that treats JSON-decoded hashes/arrays structurally.
		def deep_equal?(expected, actual)
			if expected.is_a?(Hash) && actual.is_a?(Hash)
				return false unless expected.size == actual.size

				expected.all? do |key, value|
					actual.key?(key) && deep_equal?(value, actual[key])
				end
			elsif expected.is_a?(Array) && actual.is_a?(Array)
				return false unless expected.size == actual.size

				expected.zip(actual).all? { |left, right| deep_equal?(left, right) }
			else
				expected == actual
			end
		end

		# Build a nested hash from a flat mapping of path arrays to values.
		def build_tree(flat)
			root = {}
			flat.each do |path, value|
				node = root
				path[0...-1].each do |key|
					key = key.to_s
					node[key] ||= {}
					node = node[key]
				end
				node[path.last.to_s] = value
			end
			root
		end

		# Enumerate leaf paths (paths whose terminal value is not a Hash).
		def leaf_paths(tree, prefix = [])
			return [prefix] unless tree.is_a?(Hash) && !tree.empty?

			tree.flat_map do |key, value|
				leaf_paths(value, prefix + [key.to_s])
			end
		end

		def dotted(path)
			path.map(&:to_s).join(".")
		end
	end

	module JsonIO
		module_function

		def read_json(path)
			JSON.parse(File.read(path))
		rescue Errno::ENOENT
			nil
		end

		def read_jsonl(path)
			return [] unless File.file?(path)

			File.readlines(path).filter_map do |line|
				line = line.strip
				next if line.empty?

				JSON.parse(line)
			end
		end

		def write_json(path, value)
			FileUtils.mkdir_p(File.dirname(path))
			File.write(path, JSON.pretty_generate(value) + "\n")
		end

		def write_jsonl(path, rows)
			FileUtils.mkdir_p(File.dirname(path))
			File.open(path, "w") do |file|
				rows.each { |row| file.puts(JSON.generate(row)) }
			end
		end
	end
end
