# frozen_string_literal: true

require_relative 'gsb_review/version'
require_relative 'gsb_review/model'
require_relative 'gsb_review/loader'
require_relative 'gsb_review/runner'
require_relative 'gsb_review/evidence'
require_relative 'gsb_review/planner'
require_relative 'gsb_review/double'
require_relative 'gsb_review/review'
require_relative 'gsb_review/text_report'

# GSB 旧进货单 SmarterCSV 导入配置本机复核入口。
#
# 典型用法：
#   review = GsbReview::Review.new(GsbReview::CaseLoader.load('review/sample'))
#   puts GsbReview::TextReport.plan_sheet(review)        # 补查前固定最低费用票单
#   review.apply_offline_double!                         # 回放离线补查替身
#   puts GsbReview::TextReport.handoff(review)           # 新仓补入清单
module GsbReview
end
