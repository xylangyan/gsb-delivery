# Local stand-in for a real volume/resource manager. It keeps the observable
# state of acquired volumes in memory and supports injectable revoke failures
# so rollback and resume can be exercised without any external system.
class ManagedVolumeStore
  attr_reader :released, :revoke_attempts, :held, :acquired

  def initialize
    @held = []
    @acquired = []
    @released = []
    @revoke_attempts = Hash.new(0)
    @fail_times = Hash.new(0)
  end

  def acquire(key)
    key = key.to_sym
    unless @acquired.include?(key)
      @acquired << key
      @held << key
    end
    key
  end

  # The first +times+ revoke attempts for +key+ raise; later ones succeed.
  def fail_revoke(key, times)
    @fail_times[key.to_sym] = times
  end

  def revoker_for(key)
    key = key.to_sym
    -> { revoke(key) }
  end

  def revoke(key)
    key = key.to_sym
    @revoke_attempts[key] += 1
    if @revoke_attempts[key] <= @fail_times.fetch(key, 0)
      raise "volume #{key} revoke failed on attempt #{@revoke_attempts[key]}"
    end

    @held.delete(key)
    @released << key unless @released.include?(key)
  end

  def held?(key)
    @held.include?(key.to_sym)
  end

  def released?(key)
    @released.include?(key.to_sym)
  end
end
