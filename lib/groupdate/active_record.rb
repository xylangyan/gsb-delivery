require "active_record"
require "groupdate/query_methods"
require "groupdate/relation"

ActiveRecord::Base.extend(Groupdate::QueryMethods)
ActiveRecord::Relation.include(Groupdate::Relation)

ActiveSupport::Notifications.subscribe("sql.active_record") do |*, payload|
  if payload[:sql] && payload[:sql].match?(/\A(INSERT|UPDATE|DELETE|REPLACE)/i)
    Groupdate::Cache.clear
  end
end
