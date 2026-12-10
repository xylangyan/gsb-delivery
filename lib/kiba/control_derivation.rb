module Kiba
  class Control
    # Builds an isolated, independently runnable copy of a parsed job.
    #
    # Mutable option structures (hashes, arrays and other duplicable
    # objects) referenced by several stages of the same job keep their
    # in-job sharing relationship in the copy: a table genuinely shared
    # by two stages stays a single shared table. The copies are however
    # detached from the original job and from any other derived copy, so
    # each shift version can apply its own corrections and run on its own
    # without disturbing the others.
    #
    # Stage classes and block/proc definitions cannot be duplicated and
    # are preserved by reference, exactly as they were registered.
    def derive
      duplicate = self.class.new
      # a single identity memo across the whole job preserves sharing
      # even when the same table is referenced from different sections
      # (e.g. a source and a transform)
      copied = {}
      duplicate.pre_processes.concat(DeepCopy.copy(pre_processes, copied))
      duplicate.sources.concat(DeepCopy.copy(sources, copied))
      duplicate.transforms.concat(DeepCopy.copy(transforms, copied))
      duplicate.destinations.concat(DeepCopy.copy(destinations, copied))
      duplicate.post_processes.concat(DeepCopy.copy(post_processes, copied))
      duplicate.config.merge!(DeepCopy.copy(config, copied))
      duplicate
    end
  end
end
