# frozen_string_literal: true

module ConfigStation
  # The limit config station (限值配置站).  Publishes one approved
  # correction to every site at once and tracks which versions are
  # in effect where.
  class Station
    attr_reader :sites

    def initialize
      @sites = {}
    end

    def add_site(site)
      @sites[site.id] = site
      self
    end

    def site(id)
      @sites.fetch(id.to_s)
    end

    # Publish one approved correction (同一份获准更正) to every site.
    #
    # Each reachable site that can load the correction per the
    # sign-off confirms it and returns a receipt.  A site that
    # cannot is reported as blocked and keeps its old version in
    # use; the round is never shown as fully effective while any
    # site is blocked.
    def publish(sign_off)
      missing = @sites.keys.reject { |id| sign_off.releases.key?(id) }
      unless missing.empty?
        raise ArgumentError, "sign-off carries no release version for: #{missing.join(', ')}"
      end

      plans = {}
      receipts = {}
      blocked = {}

      @sites.each_value do |site|
        if !site.reachable?
          blocked[site.id] = BlockedSite.new(site_id: site.id, version_in_use: site.version, reason: :unreachable)
        elsif sign_off.version <= site.version
          # Crossed arrival: the site already runs a newer version
          # that covers this correction.
          receipts[site.id] = site.confirm(sign_off, nil)
        elsif (plan = best_plan_for(site, sign_off))
          plans[site.id] = plan
          receipts[site.id] = site.confirm(sign_off, plan)
        else
          blocked[site.id] = BlockedSite.new(site_id: site.id, version_in_use: site.version, reason: :cannot_load)
        end
      end

      PublishResult.new(sign_off: sign_off, plans: plans, receipts: receipts, blocked: blocked, station: self)
    end

    # The highest correction version every site has confirmed.  A
    # version still waiting on another site never shows as current.
    def current_version
      return nil if @sites.empty?

      common = nil
      @sites.each_value do |site|
        common = common.nil? ? site.confirmed_versions : (common & site.confirmed_versions)
      end
      common.max
    end

    # Versions confirmed by at least one site but not yet by all;
    # each remains queryable per site in the meantime.
    def pending_versions
      all = @sites.values.flat_map(&:confirmed_versions).uniq
      all.reject { |v| @sites.values.all? { |s| s.confirmed?(v) } }.sort
    end

    # What the station shows: the version in effect everywhere, the
    # versions still pending, and each site's version in use.
    def status
      {
        current_version: current_version,
        pending_versions: pending_versions,
        sites: @sites.transform_values { |site| { version: site.version, reachable: site.reachable? } },
      }
    end

    private

    # The valid candidate touching the fewest authorized locations.
    def best_plan_for(site, sign_off)
      old_data = Volume.load(site.volume_yaml)
      Planner.new(old_data, sign_off).candidates
               .select { |plan| honors_sign_off?(plan, old_data, sign_off) }
               .min_by(&:touched_count)
    rescue VolumeError
      nil
    end

    # A plan honors the sign-off when, after actually loading its
    # YAML: every item's locations read the approved content from one
    # shared source, and nothing the sign-off does not authorize has
    # changed.
    def honors_sign_off?(plan, old_data, sign_off)
      loaded = Volume.load(plan.yaml)

      sign_off.items.each do |item|
        values = item.locations.map { |path| PlainData.fetch_path(loaded, path) }
        return false if values.any? { |value| value.equal?(PlainData::MISSING) }

        first = values.first
        if first.is_a?(Hash) || first.is_a?(Array)
          # Shared limits are checked on the actually loaded mapping:
          # independent copies with the same value count as diverged.
          return false unless values.all? { |value| value.equal?(first) }
        end
        return false unless first == item.content
      end

      authorized = sign_off.authorized_locations
      PlainData.prune(old_data, authorized) == PlainData.prune(loaded, authorized)
    rescue VolumeError
      false
    end
  end

  # A site that could not take a correction: unreachable, or unable
  # to load it per the sign-off.  The old version stays in use.
  class BlockedSite
    attr_reader :site_id, :version_in_use, :reason

    def initialize(site_id:, version_in_use:, reason:)
      @site_id = site_id
      @version_in_use = version_in_use
      @reason = reason
    end
  end

  # The outcome of publishing one correction to every site.
  class PublishResult
    attr_reader :sign_off, :plans, :receipts, :blocked

    def initialize(sign_off:, plans:, receipts:, blocked:, station:)
      @sign_off = sign_off
      @plans = plans
      @receipts = receipts
      @blocked = blocked
      @station = station
    end

    # True only when no site was blocked.  A half update is never
    # shown as officially effective.
    def effective?
      @blocked.empty?
    end

    # What the config station shows for this round: which sites
    # confirmed, which are blocked with their old version in use,
    # and the version currently in effect across every site.
    def status
      {
        effective: effective?,
        current_version: @station.current_version,
        pending_versions: @station.pending_versions,
        confirmed: @receipts.transform_values(&:version),
        blocked: @blocked.transform_values do |site|
          { version_in_use: site.version_in_use, reason: site.reason }
        end,
      }
    end
  end
end
