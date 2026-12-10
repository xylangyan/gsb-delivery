# frozen_string_literal: true

require "monitor"
require "securerandom"

module Hanami
  module Utils
    module Receiving
      # The receiving and inspection service.
      #
      # Every operation runs under one monitor, so parallel receive requests for
      # one item produce one receipt, reruns address the same receipt, and a
      # repeated callback cannot alter another item.
      #
      # @since 3.0.2
      class Service
        # @since 3.0.2
        def initialize(clock: -> { Time.now }, ids: -> { SecureRandom.uuid })
          @recipes = {}
          @receipts = {}
          @items = {}
          @approvals = {}
          @clock = clock
          @ids = ids
          @monitor = Monitor.new
        end

        # Registers a recipe version.
        #
        # @since 3.0.2
        def register_recipe(recipe_no:, version:, checks:)
          synchronize do
            key = [recipe_no.to_s, version]
            raise RecipeConflict, "recipe #{key.join("/")} already exists" if @recipes.key?(key)

            @recipes[key] = Recipe.new(recipe_no: recipe_no, version: version, checks: checks)
          end
        end

        # Withdraws a recipe version.
        #
        # Existing receipts keep their basis. A same-named check under another
        # active recipe remains findable for new items.
        #
        # @since 3.0.2
        def withdraw_recipe(recipe_no:, version:)
          synchronize do
            key = [recipe_no.to_s, version]
            recipe = @recipes.fetch(key) { raise UnknownRecipe, "unknown recipe #{key.join("/")}" }
            raise InvalidTransition, "recipe #{key.join("/")} is already withdrawn" if recipe.withdrawn?

            @recipes[key] = recipe.withdraw
          end
        end

        # @since 3.0.2
        def check_available?(name)
          synchronize { active_recipes.any? { |recipe| recipe.check(name) } }
        end

        # @since 3.0.2
        def available_checks(name)
          synchronize { active_recipes.filter_map { |recipe| recipe.check(name) } }
        end

        # Accepts one physical item.
        #
        # `recipe_no` may be one recipe or an array of recipes. Combined
        # inspections deduplicate same-named checks, and each retained
        # definition keeps its own recipe number and original item number.
        #
        # Repeating acceptance for the same item returns the same receipt.
        #
        # @since 3.0.2
        def accept_item(item_id:, recipe_no: nil, version: nil, recipes: nil)
          synchronize do
            item = item_id.to_s
            existing = @items[item]
            return existing if existing

            batch = normalize_recipe_request(recipe_no, version, recipes)
            checks = combined_checks(batch)
            receipt = Receipt.new(
              id: @ids.call,
              item_id: item,
              recipe: batch.first,
              checks: checks,
              acceptance: {
                recipe_no: batch.map(&:recipe_no).uniq.join(","),
                version: batch.map(&:version).join(","),
                recipes: batch.map { |recipe| {recipe_no: recipe.recipe_no, version: recipe.version} },
                accepted_at: @clock.call
              }
            )

            store(receipt)
          end
        end

        # @since 3.0.2
        def receipt_for(item_id)
          synchronize do
            @items.fetch(item_id.to_s) { raise UnknownReceipt, "unknown item #{item_id}" }
          end
        end

        # @since 3.0.2
        def receipt_for_receipt(receipt_id)
          synchronize do
            @receipts.fetch(receipt_id.to_s) { raise UnknownReceipt, "unknown receipt #{receipt_id}" }
          end
        end

        # @since 3.0.2
        def receipt_id_for(item_id)
          receipt_for(item_id).id
        end

        # Starts a check.
        #
        # Repeating the start for the same check is idempotent; it does not
        # restart other checks.
        #
        # @since 3.0.2
        def start_check(item_id:, check:)
          update(item_id) do |receipt|
            replace_record(receipt, fetch_record(receipt, check).start)
          end
        end

        # Records a check completed without an explicit start.
        #
        # @since 3.0.2
        def complete_check(item_id:, check:, waiting_external: false)
          update(item_id) do |receipt|
            record = fetch_record(receipt, check)
            record = record.start if record.pending?
            replace_record(receipt, record.finish(awaiting_external: waiting_external))
          end
        end

        # Stops a check before completion.
        #
        # @since 3.0.2
        def stop_check(item_id:, check:, reason:)
          update(item_id) do |receipt|
            replace_record(receipt, fetch_record(receipt, check).stop(reason: reason))
          end
        end

        # Records a check error.
        #
        # @since 3.0.2
        def error_check(item_id:, check:, reason:)
          update(item_id) do |receipt|
            replace_record(receipt, fetch_record(receipt, check).fail(reason: reason))
          end
        end

        # Pauses an item awaiting an external paper document.
        #
        # @since 3.0.2
        def pause_item(item_id:, check: nil)
          update(item_id) do |receipt|
            unless receipt.started_checks.empty?
              raise InvalidTransition, "receipt #{receipt.id} has an unfinished check"
            end

            record = check ? fetch_record(receipt, check) : receipt.checks.find(&:awaiting_external?)
            unless record&.awaiting_external?
              raise InvalidTransition, "no completed check is waiting for external paper"
            end

            receipt.copy(state: :paused)
          end
        end

        # Resumes a paused item with a separate request.
        #
        # @since 3.0.2
        def resume_item(item_id:)
          update(item_id) do |receipt|
            raise NotResumable, "receipt #{receipt.id} cannot be resumed" unless receipt.can_resume?

            receipt.copy(state: :received)
          end
        end

        # Closes an item.
        #
        # A closed receipt records its actual outcome: `:completed` for a
        # normal finish, `:stopped` when a check was stopped early, and
        # `:errored` when a check failed. Unexecuted checks remain blank. A
        # check that is still started but unfinished prevents closing.
        #
        # @since 3.0.2
        def close_item(item_id:)
          update(item_id) do |receipt|
            running = receipt.started_checks
            unless running.empty?
              raise InvalidTransition, "receipt #{receipt.id} has a started check"
            end

            receipt.copy(state: :closed, completion: completion_for(receipt))
          end
        end

        # Registers a supervisor approval for the unstarted tail of a receipt.
        #
        # @since 3.0.2
        def register_approval(receipt_id:, recipe_no:, version:, source: "supervisor", checks: nil)
          synchronize do
            receipt = receipt_from_id(receipt_id)
            target = resolve_recipe(recipe_no, version)

            candidates = checks ? select_approved_checks(receipt, target, checks) : tail_checks(receipt, target)
            raise InvalidApproval, "receipt #{receipt.id} has no unstarted tail" if candidates.empty?

            approval = Approval.new(
              id: @ids.call,
              receipt_id: receipt.id,
              target: target,
              checks: candidates,
              source: source,
              issued_at: @clock.call
            )

            @approvals[approval.id] = approval
          end
        end

        # Transfers a receipt to the approval's target recipe.
        #
        # Completed checks keep their original definitions. Only approved,
        # genuinely unstarted tail checks may be rebound.
        #
        # @since 3.0.2
        def transfer_item(item_id:, approval_id:)
          synchronize do
            receipt = receipt_for(item_id)
            raise InvalidTransition, "receipt #{receipt.id} is closed" if receipt.closed?

            approval = fetch_approval(approval_id)
            unless approval.receipt_id == receipt.id
              raise ReceiptMismatch, "approval belongs to another receipt"
            end

            if receipt.recipe.id == approval.target.id && receipt.approvals.include?(approval)
              return receipt
            end

            begin
              validate_transferable_prefix!(receipt, approval.target)
              validate_approval!(receipt, approval)
            rescue TransferRejected => e
              store(receipt.with_rejection(e.reasons, approval_id: approval.id, at: @clock.call))
              raise
            end

            moved = receipt.copy(
              recipe: approval.target,
              checks: transfer_checks(receipt, approval),
              approvals: receipt.approvals + [approval],
              acceptance: receipt.acceptance.merge(
                transferred_to: {
                  recipe_no: approval.target.recipe_no,
                  version: approval.target.version,
                  approval_id: approval.id,
                  source: approval.source
                }
              ),
              rejection: nil
            )

            store(moved)
          end
        end

        # @since 3.0.2
        def transfer_gaps(item_id:, recipe_no:, version:)
          synchronize do
            receipt_for(item_id).transfer_gaps(resolve_recipe(recipe_no, version))
          end
        end

        # @since 3.0.2
        def response(item_id)
          synchronize { build_response(receipt_for(item_id)) }
        end

        # Answers using only the given receipt.
        #
        # @since 3.0.2
        def response_for_receipt(receipt_id)
          synchronize { build_response(receipt_from_id(receipt_id)) }
        end

        # @since 3.0.2
        def recipes
          synchronize { @recipes.values.map(&:to_h) }
        end

        private

        def synchronize(&block)
          @monitor.synchronize(&block)
        end

        def active_recipes
          @recipes.values.select(&:active?)
        end

        def normalize_recipe_request(recipe_no, version, recipes)
          entries = recipes || [recipe_no]
          entries = [entries] unless entries.is_a?(Array)

          entries.map do |entry|
            case entry
            when Recipe
              if entry.withdrawn?
                raise UnknownRecipe, "recipe #{entry.recipe_no}/#{entry.version} is withdrawn"
              end
              entry
            when Hash
              attributes = entry.transform_keys(&:to_sym)
              resolve_recipe(attributes.fetch(:recipe_no), attributes[:version])
            else
              resolve_recipe(entry, version)
            end
          end
        end

        def combined_checks(recipes)
          definitions = recipes.flat_map(&:ordered_checks)
          definitions.each_with_object([]) do |definition, list|
            list << definition unless list.any? { |existing| existing.name == definition.name }
          end.freeze
        end

        def resolve_recipe(recipe_no, version)
          recipe = if version.nil?
            active_recipes
              .select { |candidate| candidate.recipe_no == recipe_no.to_s }
              .max_by(&:version) ||
              raise(UnknownRecipe, "no active recipe #{recipe_no}")
          else
            @recipes.fetch([recipe_no.to_s, version]) do
              raise UnknownRecipe, "unknown recipe #{recipe_no}/#{version}"
            end
          end

          raise UnknownRecipe, "recipe #{recipe.recipe_no}/#{recipe.version} is withdrawn" unless recipe.active?

          recipe
        end

        def receipt_from_id(receipt_id)
          @receipts.fetch(receipt_id.to_s) { raise UnknownReceipt, "unknown receipt #{receipt_id}" }
        end

        def fetch_approval(approval_id)
          @approvals.fetch(approval_id.to_s) { raise UnknownReceipt, "unknown approval #{approval_id}" }
        end

        def store(receipt)
          @receipts[receipt.id] = receipt
          @items[receipt.item_id] = receipt
          receipt
        end

        def update(item_id)
          synchronize do
            receipt = receipt_for(item_id)
            raise InvalidTransition, "receipt #{receipt.id} is closed" if receipt.closed?

            store(yield(receipt))
          end
        end

        def fetch_record(receipt, name)
          receipt.check(name) ||
            raise(UnknownCheck, "check #{name} is not on receipt #{receipt.id}")
        end

        def replace_record(receipt, record)
          checks = receipt.checks.map do |existing|
            existing.definition.name == record.definition.name ? record : existing
          end
          receipt.copy(checks: checks)
        end

        def completion_for(receipt)
          {
            completed_at: @clock.call,
            entered: receipt.checks.sum { |record| record.entries || 0 },
            completed: receipt.checks.sum { |record| record.completions || 0 },
            checks: receipt.checks.map do |record|
              {
                name: record.definition.name,
                state: record.state,
                entries: record.entries,
                completions: record.completions
              }
            end
          }
        end

        def validate_transferable_prefix!(receipt, target)
          reasons = receipt.transfer_gaps(target)

          failed = receipt.checks.select(&:failed?)
          failed.each do |record|
            reasons << {
              code: :check_failed,
              check: record.definition.name,
              original_no: record.definition.original_no,
              message: "check #{record.definition.name} stopped or errored and cannot transfer"
            }
          end

          running = receipt.started_checks
          running.each do |record|
            reasons << {
              code: :check_started,
              check: record.definition.name,
              original_no: record.definition.original_no,
              message: "started check #{record.definition.name} is not an unstarted tail check"
            }
          end

          raise TransferRejected.new(reasons.uniq) if reasons.any?
        end

        def validate_approval!(receipt, approval)
          reasons = []
          receipt.checks.each do |record|
            approved = approval.check_named(record.definition.name)
            next unless approved

            definition = approval.target.check(record.definition.name)
            if definition.nil?
              reasons << approval_gap(:approval_check_missing, record)
            elsif definition.check_no != approved[:check_no] ||
                definition.original_no != approved[:original_no] ||
                definition.version != approval.version
              reasons << approval_gap(:approval_check_mismatch, record)
            elsif !record.pending?
              reasons << approval_gap(:approval_covers_started_check, record)
            end
          end

          raise TransferRejected.new(reasons) if reasons.any?
        end

        def approval_gap(code, record)
          {
            code: code,
            check: record.definition.name,
            original_no: record.definition.original_no,
            message: "approval check #{record.definition.name} does not cover an unstarted target tail check"
          }
        end

        def select_approved_checks(receipt, target, checks)
          checks.map do |entry|
            name = entry.is_a?(Hash) ? entry[:name] || entry["name"] : entry
            record = receipt.check(name)
            if record && !record.pending?
              raise InvalidApproval, "approval check #{name} is not unstarted"
            end

            definition = target.check(name)
            raise InvalidApproval, "approval check #{name} is not in the target recipe" unless definition

            approval_entry(definition)
          end
        end

        def tail_checks(receipt, target)
          boundary = receipt.executed_checks.map do |record|
            target.check(record.definition.name)&.position
          end.compact.max

          target.ordered_checks.filter_map do |definition|
            next if boundary && definition.position <= boundary

            existing = receipt.check(definition.name)
            next if existing && !existing.pending?

            approval_entry(definition)
          end
        end

        def approval_entry(definition)
          {
            recipe_no: definition.recipe_no,
            version: definition.version,
            check_no: definition.check_no,
            original_no: definition.original_no,
            name: definition.name
          }
        end

        def transfer_checks(receipt, approval)
          completed = receipt.executed_checks
          approved = approval.checks.filter_map do |entry|
            definition = approval.target.check(entry[:name])
            next unless definition

            CheckRecord.new(definition: definition)
          end

          (completed + approved).freeze
        end

        def build_response(receipt)
          Response.new(
            item_id: receipt.item_id,
            receipt_id: receipt.id,
            state: receipt.state,
            outcome: receipt.outcome,
            recipe: receipt.recipe,
            acceptance: receipt.acceptance,
            checks: receipt.checks.map(&:to_h),
            approvals: receipt.approvals.map(&:to_h),
            retained_recipes: receipt.retained_recipes,
            rejection: receipt.rejection,
            completion: receipt.completion,
            created_at: @clock.call
          )
        end
      end
    end
  end
end
