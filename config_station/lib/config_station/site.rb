# frozen_string_literal: true

module ConfigStation
  # One site (站点) with its cabinets.  Keeps the installed volume,
  # every published version so old releases can be reopened as-is,
  # and the frozen active configuration that real runs query.
  class Site
    attr_reader :id

    def initialize(id, volume_yaml)
      @id = id.to_s
      @history = {}
      @confirmed = []
      @reachable = true
      install(volume_yaml, 0)
    end

    # The correction version currently in effect at this site.
    attr_reader :version

    # Every correction version this site has confirmed, including
    # the initially installed version 0.
    def confirmed_versions
      @confirmed.dup
    end

    def confirmed?(version)
      @confirmed.include?(version)
    end

    # A site that "did not connect" (没接上) is unreachable; the
    # station reports it as blocked instead of silently skipping it.
    def reachable?
      @reachable
    end

    def offline!
      @reachable = false
    end

    def online!
      @reachable = true
    end

    # The frozen active configuration.  Shared lower-level config
    # stays shared and read-only, and remains queryable in real runs.
    attr_reader :config

    # Query the active (read-only) configuration by path.
    def query(path)
      value = PlainData.fetch_path(@config, path)
      raise KeyError, "site #{@id} has no location #{path.join('/')}" if value.equal?(PlainData::MISSING)

      value
    end

    # True when two locations of the active configuration are the
    # same object.
    def shared?(path_a, path_b)
      Volume.shared?(@config, path_a, path_b)
    end

    # The cabinets of this site with their effective values.
    def cabinets
      base = @config.is_a?(Hash) ? @config : {}
      base["cabinets"].is_a?(Hash) ? base["cabinets"] : base
    end

    # The volume YAML currently in use.
    def volume_yaml
      @history[@version]
    end

    # Reopen a previously published version exactly as it was
    # published; returns the freshly loaded plain data.
    def reopen(version)
      yaml = @history[version]
      raise KeyError, "site #{@id} has no published version #{version}" unless yaml

      Volume.load(yaml)
    end

    # Confirm a correction per its sign-off.  +plan+ is the publish
    # result the station chose for this site (nil when the correction
    # is already covered by a newer version).  Returns a Receipt.
    #
    # Raises VolumeError when the volume cannot be loaded per the
    # sign-off; the site then keeps its old version in use.
    def confirm(sign_off, plan)
      if sign_off.version <= @version
        # Crossed arrival of an already superseded correction: the
        # configuration in use covers it, just record confirmation.
        record_confirmation(sign_off.version)
        return build_receipt(sign_off, applied: false)
      end

      loaded = Volume.load(plan.yaml)
      @version = sign_off.version
      @history[@version] = plan.yaml
      @config = PlainData.deep_freeze(loaded)
      record_confirmation(sign_off.version)
      build_receipt(sign_off, applied: true)
    end

    private

    def install(yaml, version)
      @config = PlainData.deep_freeze(Volume.load(yaml))
      @version = version
      @history[version] = yaml
      record_confirmation(version)
    end

    def record_confirmation(version)
      @confirmed << version unless @confirmed.include?(version)
    end

    def build_receipt(sign_off, applied:)
      sharing = {}
      sign_off.items.each do |item|
        item.locations.each_cons(2) do |a, b|
          sharing[[a, b]] = shared?(a, b)
        end
      end

      Receipt.new(
        site_id: @id,
        version: @version,
        release: sign_off.release_for(@id),
        cabinet_values: cabinets.dup,
        sharing: sharing,
        applied: applied
      )
    end
  end
end
