# frozen_string_literal: true

module ConfigStation
  # Builds candidate publish results for one site and one sign-off.
  #
  # Two realizations are considered:
  #
  # rebind::  write the approved content once and point every
  #           authorized location of the item at that single object.
  #           Always realizable unless a location cannot be reached
  #           in this volume; touches every listed location.
  # minimal:: where an item's locations already share one object,
  #           correct that object in place so only the anchor
  #           position is touched and every alias keeps reading from
  #           the same source; remaining items fall back to rebind.
  #
  # Of the candidates that load cleanly per the sign-off, the station
  # keeps the one touching the fewest authorized locations.
  class Planner
    def initialize(site_data, sign_off)
      @site_data = site_data
      @sign_off = sign_off
    end

    def candidates
      [minimal_plan, rebind_plan].compact
    end

    private

    def rebind_plan
      build_plan(:rebind) do |data, item, plan|
        shared = PlainData.deep_dup(item.content)
        item.locations.each do |path|
          return nil unless PlainData.assign_path(data, path, shared)

          plan.touch(path)
        end
      end
    end

    def minimal_plan
      in_place_used = false
      plan = build_plan(:minimal) do |data, item, plan|
        targets = item.locations.map { |path| PlainData.fetch_path(data, path) }
        shared = targets.first

        if !shared.equal?(PlainData::MISSING) &&
           targets.all? { |target| target.equal?(shared) } &&
           replaceable?(shared, item.content)
          replace_contents(shared, item.content)
          plan.touch(item.locations.first)
          in_place_used = true
        else
          new_shared = PlainData.deep_dup(item.content)
          item.locations.each do |path|
            return nil unless PlainData.assign_path(data, path, new_shared)

            plan.touch(path)
          end
        end
      end
      # Without any in-place correction this is just the rebind plan.
      plan if in_place_used
    end

    def build_plan(strategy)
      data = PlainData.deep_dup(@site_data)
      plan = Plan.new(strategy: strategy, data: data)
      @sign_off.items.each { |item| yield(data, item, plan) }
      plan
    end

    def replaceable?(target, content)
      (target.is_a?(Hash) && content.is_a?(Hash)) ||
        (target.is_a?(Array) && content.is_a?(Array))
    end

    def replace_contents(target, content)
      seen = {}
      target.clear
      if target.is_a?(Hash)
        content.each { |key, value| target[key] = PlainData.deep_dup(value, seen) }
      else
        content.each { |value| target << PlainData.deep_dup(value, seen) }
      end
    end
  end
end
