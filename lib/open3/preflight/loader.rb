# frozen_string_literal: true

require "json"
require "yaml"
require_relative "scenario"
require_relative "graph"

module Open3
  module Preflight
    # Loads a scenario from a Ruby DSL file or a JSON/YAML declarative file.
    #
    # Declarative redirect spec encoding:
    #   ":out"                 -> :out symbol
    #   [":child", ":out"]     -> [:child, :out] port reference
    #   {"child" => "out"}     -> [:child, :out]
    #   {"receiver" => "id"}   -> ReceiverBinding
    #   "receiver:id"          -> ReceiverBinding
    #   "path/to/file"         -> file path passed to spawn
    class ScenarioLoader
      def self.load(path)
        path = File.expand_path(path)
        ext = File.extname(path).downcase
        case ext
        when ".rb" then load_ruby(path)
        when ".json" then from_h(JSON.parse(File.read(path)), base_dir: File.dirname(path))
        when ".yml", ".yaml" then from_h(YAML.safe_load(File.read(path), aliases: false),
                                          base_dir: File.dirname(path))
        else
          raise ScenarioLoadError, "unsupported scenario format #{ext.inspect} (use .rb/.json/.yml)"
        end
      end

      def self.load_ruby(path)
        content = File.read(path)
        scenario = Scenario.new(File.basename(path))
        dsl = ScenarioDSL.new(scenario)
        result = dsl.instance_eval(content, path)
        return result if result.is_a?(Scenario)
        scenario.validate!
        scenario
      rescue ScenarioLoadError
        raise
      rescue StandardError => e
        raise ScenarioLoadError, "failed to load Ruby scenario #{path}: #{e.class}: #{e.message}"
      end

      def self.from_h(data, base_dir: Dir.pwd)
        data = data.transform_keys(&:to_s)
        scenario = Scenario.new(data["name"] || "loaded-scenario")
        scenario.timeout = data["timeout"].to_f if data.key?("timeout")
        scenario.eof_timeout = data["eof_timeout"].to_f if data.key?("eof_timeout")
        scenario.workdir = data["workdir"] if data["workdir"]
        scenario.formal_root = data["formal_root"] if data["formal_root"]
        scenario.expected_product = decode_bytes(data["expected_product"], data["expected_product_hex"])
        scenario.first_input = decode_bytes(data["first_input"], data["first_input_hex"])
        scenario.diagnostic_markers =
          (data["diagnostic_markers"] || {}).transform_keys(&:to_s).transform_values { |v| v.to_s.b }

        (data["stages"] || []).each do |sh|
          sh = sh.transform_keys(&:to_s)
          command = decode_command(sh["command"], base_dir)
          scenario.add_stage(Stage.new(
            sh["id"].to_s,
            label: sh["label"] || sh["id"].to_s,
            command: command,
            expected_diagnostic: sh["expected_diagnostic"]&.to_s&.b
          ))
        end

        (data["receivers"] || []).each do |rh|
          rh = rh.transform_keys(&:to_s)
          scenario.add_receiver(ReceiverSlot.new(
            rh["id"].to_s,
            label: rh["label"] || rh["id"].to_s,
            formal_path: rh["formal_path"],
            seed: rh["seed"],
            topology: (rh["topology"] || :distinct).to_sym,
            dup_of: rh["dup_of"],
            same_path_as: rh["same_path_as"],
            mode: rh["mode"] || "r+"
          ))
        end

        (data["candidates"] || []).each do |ch|
          ch = ch.transform_keys(&:to_s)
          global = decode_ports(ch["global"] || {})
          stage_redirects = {}
          (ch["stages"] || {}).each do |sid, ports|
            stage_redirects[sid.to_s] = decode_ports(ports || {})
          end
          changes = (ch["changes"] || []).map { |c| c.transform_keys(&:to_s) }
          scenario.add_candidate(Candidate.new(
            ch["id"].to_s,
            ch["cost"] || 0,
            label: ch["label"] || ch["id"].to_s,
            changes: changes,
            global_redirects: global,
            stage_redirects: stage_redirects,
            retain_parent_write_end: !!ch["retain_parent_write_end"],
            tags: (ch["tags"] || []).map(&:to_s),
            note: ch["note"]
          ))
        end

        scenario.validate!
        scenario
      end

      def self.decode_ports(ports)
        ports.transform_keys { |k| k.to_sym }.transform_values { |v| decode_spec(v) }
      end

      def self.decode_spec(value)
        case value
        when ReceiverBinding, ReceiverSlot then value
        when Hash
          value = value.transform_keys(&:to_s)
          if value.key?("child")
            [:child, value["child"].to_s.to_sym]
          elsif value.key?("receiver")
            ReceiverBinding.new(slot_id: value["receiver"].to_s)
          elsif value.key?("symbol")
            value["symbol"].to_s.to_sym
          else
            value
          end
        when Array then value.map { |part| decode_spec(part) }
        when String
          if value.start_with?("receiver:")
            ReceiverBinding.new(slot_id: value[9..])
          elsif value.start_with?(":")
            value[1..].to_sym
          else
            value
          end
        else value
        end
      end

      def self.decode_command(command, base_dir)
        case command
        when Array then command.map { |part| decode_command_part(part, base_dir) }
        when String then command
        else raise ScenarioLoadError, "stage command must be a string or array"
        end
      end

      def self.decode_command_part(part, base_dir)
        return part unless part.is_a?(String)
        if part == "ruby://current"
          RbConfig.ruby
        elsif part.start_with?("path://")
          File.expand_path(part[7..], base_dir)
        else
          part
        end
      end

      def self.decode_bytes(utf8_value, hex_value)
        if hex_value
          hex_value.to_s.scan(/../).map { |h| h.to_i(16).chr }.join.b
        elsif utf8_value
          utf8_value.to_s.b
        else
          nil
        end
      end
    end

    def self.load_scenario(path)
      ScenarioLoader.load(path)
    end
  end
end
