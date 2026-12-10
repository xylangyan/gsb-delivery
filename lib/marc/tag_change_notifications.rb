module MARC
  # Field objects can be shared between several records (or several ordered
  # views of the same catalog). When a shared field is relabeled, every
  # FieldMap index that references the field has to learn about the change so
  # tag-based lookup, traversal and serialization stay consistent.
  #
  # FieldMap registers itself as a tag observer whenever it (re)builds its
  # by-tag index. The notification updates the index in place, which also
  # works for a FieldMap whose row order has been frozen: positions never
  # move during a tag correction, only the tag key does.
  module TagChangeNotifications
    def add_tag_observer(observer)
      @tag_observers ||= []
      @tag_observers << observer unless @tag_observers.include?(observer)
      observer
    end

    def remove_tag_observer(observer)
      @tag_observers&.delete(observer)
    end

    def tag_observers
      @tag_observers ||= []
    end

    def notify_tag_change(old_tag, new_tag)
      observers = @tag_observers
      return unless observers
      observers.each do |observer|
        observer.__marc_field_tag_changed(self, old_tag, new_tag)
      end
    end
  end
end
