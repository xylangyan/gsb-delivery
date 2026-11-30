module Enumerable
  Groupdate::PERIODS.each do |period|
    define_method :"group_by_#{period}" do |*args, **options, &block|
      if period == :week && (block || !respond_to?(:scoping)) &&
          (Groupdate::DualWeekSummary.dual_options?(options) ||
            options.keys.any? { |key| Groupdate::DualWeekSummary.week_option?(key) })
        Groupdate::DualWeekSummary.build(self, args, options, &block)
      elsif block
        raise ArgumentError, "wrong number of arguments (given #{args.size}, expected 0)" if args.any?
        Groupdate::Magic::Enumerable.group_by(self, period, options, &block)
      elsif respond_to?(:scoping)
        scoping { klass.group_by_period(period, *args, **options, &block) }
      else
        raise ArgumentError, "no block given"
      end
    end
  end

  def group_by_business_week(*args, **options, &block)
    if block || !respond_to?(:scoping)
      Groupdate::DualWeekSummary.build(self, args, options, &block)
    else
      scoping { klass.group_by_business_week(*args, **options, &block) }
    end
  end
  alias_method :group_by_dual_week, :group_by_business_week
  alias_method :dual_week_summary, :group_by_business_week
  alias_method :week_reconciliation, :group_by_business_week
  alias_method :dual_week, :group_by_business_week

  def group_by_period(period, *args, **options, &block)
    if block || !respond_to?(:scoping)
      raise ArgumentError, "wrong number of arguments (given #{args.size + 1}, expected 1)" if args.any?

      Groupdate::Magic.validate_period(period, options.delete(:permit))
      send("group_by_#{period}", **options, &block)
    else
      scoping { klass.group_by_period(period, *args, **options, &block) }
    end
  end
end
