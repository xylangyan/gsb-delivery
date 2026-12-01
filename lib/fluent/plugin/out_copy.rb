#
# Fluentd
#
#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.
#

require 'fluent/plugin/multi_output'
require 'fluent/config/error'
require 'fluent/event'
require 'fluent/plugin_helper/record_accessor'
require 'set'

module Fluent::Plugin
  class CopyOutput < MultiOutput
    Fluent::Plugin.register_output('copy', self)

    desc 'If true, pass different record to each `store` plugin.'
    config_param :deep_copy, :bool, default: false, deprecated: "use 'copy_mode' parameter instead"
    desc 'Pass different record to each `store` plugin by specified method'
    config_param :copy_mode, :enum, list: [:no_copy, :shallow, :deep, :marshal, :selective], default: :no_copy

    config_section :store do
      desc 'Record paths that this store may replace or mutate (selective copy_mode only)'
      config_param :mutable_paths, :array, default: []
      desc 'Record paths that this store only reads and keeps shared by object identity (selective copy_mode only)'
      config_param :read_only_paths, :array, default: []
    end

    attr_reader :ignore_errors, :ignore_if_prev_successes, :store_path_specs

    def initialize
      super
      @ignore_errors = []
      @ignore_if_prev_successes = []
      @store_path_specs = []
    end

    def configure(conf)
      super

      @copy_proc = gen_copy_proc
      @store_copy_procs = nil
      if @copy_mode == :selective
        @store_path_specs = @stores.map { |store|
          build_path_spec(store.mutable_paths, store.read_only_paths)
        }
        @store_copy_procs = @store_path_specs.map { |spec|
          if spec[:mutable].empty? && spec[:read_only].empty?
            nil
          else
            SelectiveRecordCopier.new(spec).method(:call)
          end
        }
      else
        @stores.each do |store|
          if !store.mutable_paths.empty? || !store.read_only_paths.empty?
            raise Fluent::ConfigError, "mutable_paths/read_only_paths in <store> are available only when copy_mode is 'selective'"
          end
        end
      end
      @stores.each_with_index { |store, i|
        if i == 0 && store.arg.include?('ignore_if_prev_success')
          raise Fluent::ConfigError, "ignore_if_prev_success must specify 2nd or later <store> directives"
        end
        @ignore_errors << (store.arg.include?('ignore_error'))
        @ignore_if_prev_successes << (store.arg.include?('ignore_if_prev_success'))
      }
      if @ignore_errors.uniq.size == 1 && @ignore_errors.include?(true) && !@ignore_if_prev_successes.include?(true)
        log.warn "ignore_errors are specified in all <store>, but ignore_if_prev_success is not specified. Is this intended?"
      end
    end

    def multi_workers_ready?
      true
    end

    def process(tag, es)
      unless es.repeatable?
        m = Fluent::MultiEventStream.new
        es.each {|time,record|
          m.add(time, record)
        }
        es = m
      end

      selective_streams = nil
      if @copy_mode == :selective
        selective_streams = build_selective_streams(es)
      end

      success = Array.new(outputs.size)
      outputs.each_with_index do |output, i|
        begin
          if i > 0 && success[i - 1] && @ignore_if_prev_successes[i]
            log.debug "ignore copy because prev_success in #{output.plugin_id}", index: i
          else
            branch_es = if @copy_mode == :selective
                          selective_streams[i]
                        elsif @copy_proc
                          @copy_proc.call(es)
                        else
                          es
                        end
            output.emit_events(tag, branch_es)
            success[i] = true
          end
        rescue => e
          if @ignore_errors[i]
            log.error "ignore emit error in #{output.plugin_id}", error: e
          else
            raise e
          end
        end
      end
    end

    private

    def build_selective_streams(es)
      streams = Array.new(outputs.size) { Fluent::MultiEventStream.new }
      es.each do |time, record|
        @store_copy_procs.each_with_index do |copy_proc, i|
          streams[i].add(time, copy_proc ? copy_proc.call(record) : record)
        end
      end
      streams
    end

    def build_path_spec(mutable_path_params, read_only_path_params)
      mutable_paths = mutable_path_params.map { |param| [param, parse_path(param)] }
      read_only_paths = read_only_path_params.map { |param| [param, parse_path(param)] }

      read_only_paths.each do |read_only_param, read_only_path|
        conflicting = mutable_paths.find { |_param, mutable_path|
          path_prefix?(read_only_path, mutable_path) || path_prefix?(mutable_path, read_only_path)
        }
        if conflicting
          raise Fluent::ConfigError,
                "read_only_paths '#{read_only_param}' conflicts with mutable_paths '#{conflicting.first}'"
        end
      end

      {
        mutable: Set.new(mutable_paths.map(&:last)),
        read_only: Set.new(read_only_paths.map(&:last)),
      }
    end

    def parse_path(param)
      keys = Fluent::PluginHelper::RecordAccessor::Accessor.parse_parameter(param)
      keys.is_a?(Array) ? keys : [keys]
    end

    def path_prefix?(prefix, path)
      path[0, prefix.length] == prefix
    end

    def gen_copy_proc
      @copy_mode = :shallow if @deep_copy

      case @copy_mode
      when :no_copy
        nil
      when :shallow
        Proc.new { |es| es.dup }
      when :deep
        Proc.new { |es|
          packer = Fluent::MessagePackFactory.msgpack_packer
          times = []
          records = []
          es.each { |time, record|
            times << time
            packer.pack(record)
          }
          Fluent::MessagePackFactory.msgpack_unpacker.feed_each(packer.full_pack) { |record|
            records << record
          }
          Fluent::MultiEventStream.new(times, records)
        }
      when :marshal
        Proc.new { |es|
          new_es = Fluent::MultiEventStream.new
          es.each { |time, record|
            new_es.add(time, Marshal.load(Marshal.dump(record)))
          }
          new_es
        }
      when :selective
        nil
      end
    end

    # Builds per-store record copies that isolate declared mutable subtrees while
    # sharing every other object by identity. A container is rebuilt only when it
    # actually contains an isolated subtree, so replacing one reference never
    # disconnects its siblings. Aliasing inside a record is kept (two keys that
    # reference the same object keep referencing the same copy), and distinct
    # objects are never merged even when their contents are equal.
    class SelectiveRecordCopier
      def initialize(path_spec)
        @mutable_paths = path_spec[:mutable]
        @read_only_paths = path_spec[:read_only]
      end

      def call(record)
        copy_value(record, [], {})
      end

      private

      def copy_value(value, path, memo)
        if @mutable_paths.include?(path)
          # Immutable scalars cannot be changed in place; returning the same
          # value is fine because the parent container is still rebuilt when
          # it sees that this child path is declared mutable.
          return value unless value.is_a?(Hash) || value.is_a?(Array) || value.is_a?(String)

          id = value.object_id
          return memo[id] if memo.key?(id)

          clone = deep_dup(value, memo)
          memo[id] = clone
          return clone
        end

        return value unless value.is_a?(Hash) || value.is_a?(Array) || value.is_a?(String)

        id = value.object_id
        return memo[id] if memo.key?(id)

        if @read_only_paths.include?(path)
          memo[id] = value
          return value
        end

        # Strings that are not declared mutable stay shared, like the large
        # read-only raw text carried by every branch.
        return value if value.is_a?(String)

        clone = value.is_a?(Hash) ? {} : []
        # Register before filling so cyclic references resolve to this clone.
        memo[id] = clone
        changed = false
        if value.is_a?(Hash)
          value.each do |key, child|
            child_path = path + [key]
            cloned_child = copy_value(child, child_path, memo)
            clone[key] = cloned_child
            changed ||= !cloned_child.equal?(child) || @mutable_paths.include?(child_path)
          end
        else
          value.each_with_index do |child, index|
            child_path = path + [index]
            cloned_child = copy_value(child, child_path, memo)
            clone[index] = cloned_child
            changed ||= !cloned_child.equal?(child) || @mutable_paths.include?(child_path)
          end
        end

        unless changed
          memo[id] = value
          return value
        end

        clone
      end

      def deep_dup(value, memo)
        return value.dup if value.is_a?(String)
        return value unless value.is_a?(Hash) || value.is_a?(Array)

        id = value.object_id
        return memo[id] if memo.key?(id)

        clone = value.is_a?(Hash) ? {} : []
        memo[id] = clone
        if value.is_a?(Hash)
          value.each do |key, child|
            clone[key] = deep_dup(child, memo)
          end
        else
          value.each do |child|
            clone << deep_dup(child, memo)
          end
        end
        clone
      end
    end
  end
end
