# frozen_string_literal: true

# Offline forensic reconstruction for GSB1109-PERSONAL-60099.
#
# Everything here is synthetic local fixture data. The replay drives the
# repository's own +HTTP::Redirector+ and +HTTP::Request+ classes through an
# in-process offline transport double; no socket or host is ever contacted.
module GSBArchive
  # Local-only HMAC key for the synthetic archival receipts ("签单"). It is not
  # a secret and never leaves this offline fixture.
  LOCAL_SIGNING_KEY = "gsb1109-personal-60099::local-synthetic-receipt-key::offline".freeze

  RECEIPT_SIGNER = "GSB1109-ARCHIVE-LOCAL-SIGNER-01".freeze

  def self.sha256(body)
    require "digest"
    Digest::SHA256.hexdigest(body)
  end

  def self.sign_receipt(payload)
    require "openssl"
    OpenSSL::HMAC.hexdigest("SHA256", LOCAL_SIGNING_KEY, payload)
  end

  # A single recorded response capture from one Ruby HTTP receiver.
  Capture = Struct.new(
    :id, :receiver, :status, :location, :body, :derived_from, :kind, :note,
    keyword_init: true
  ) do
    def redirect?
      HTTP::Redirector::REDIRECT_CODES.include?(status)
    end

    def body_sha256
      body ? GSBArchive.sha256(body) : nil
    end

    def to_h
      {
        id: id,
        receiver: receiver,
        kind: kind,
        status: status,
        location: location,
        derived_from: derived_from,
        body_sha256: body_sha256,
        body_bytes: body&.bytesize,
        note: note
      }
    end
  end

  class Capture
    KIND_REAL = :real
    KIND_EXPERIMENT = :experiment
  end

  # One scripted exchange binding: a request identity that the offline double
  # answers with a particular capture. Request identity is the actual verb and
  # the actual URI produced by the library during replay.
  RouteBinding = Struct.new(:verb, :uri, :capture_id, keyword_init: true) do
    def matches?(request_verb, request_uri)
      verb.to_s == request_verb.to_s && uri == request_uri
    end

    def to_h
      { verb: verb, uri: uri, capture_id: capture_id }
    end
  end

  # A row of the work order's "allowed attribution request table": one real
  # initiation (the initial HTTP request) plus the ordered capture ids its
  # recorded chain is made of.
  Initiation = Struct.new(
    :id, :label, :receiver, :verb, :uri, :routes, :note,
    keyword_init: true
  ) do
    def capture_ids
      routes.map(&:capture_id)
    end

    def to_h
      {
        id: id,
        label: label,
        receiver: receiver,
        initial_method: verb.to_s.upcase,
        initial_uri: uri,
        capture_chain: capture_ids,
        routes: routes.map(&:to_h),
        note: note
      }
    end
  end

  # A known final archive signed receipt ("确知的最终落档签单"). The signature
  # is an HMAC-SHA256 over `capture_id|final_url|body_sha256` with the local
  # synthetic key; verification is fully offline.
  Receipt = Struct.new(
    :id, :capture_id, :final_url, :body_sha256, :signer, :signature,
    keyword_init: true
  ) do
    def payload
      [capture_id, final_url, body_sha256].join("|")
    end

    def valid?
      GSBArchive.sign_receipt(payload) == signature
    end

    def matches_terminal?(capture_id, final_url, digest)
      self.capture_id == capture_id && final_url == final_url && body_sha256 == digest && valid?
    end

    def to_h
      {
        id: id,
        capture_id: capture_id,
        final_url: final_url,
        body_sha256: body_sha256,
        signer: signer,
        payload: payload,
        signature: signature,
        valid: valid?
      }
    end
  end

  # A daily report ("日报") as retained by the archive: the URL token the index
  # wrote, the physical body digest (实物摘要) it quotes, an optional signed
  # receipt reference, and the initiations the work order permits attributing
  # it to.
  DailyReport = Struct.new(
    :id, :title, :registered_url, :claimed_sha256, :receipt_id,
    :allowed_initiation_ids, :signed, :note,
    keyword_init: true
  ) do
    def to_h
      {
        id: id,
        title: title,
        registered_url: registered_url,
        claimed_sha256: claimed_sha256,
        receipt_id: receipt_id,
        signed: signed,
        allowed_initiation_ids: allowed_initiation_ids,
        note: note
      }
    end
  end

  # The complete synthetic archive: captures, route bindings, the allowed
  # attribution table, signed receipts and the daily reports to reconcile.
  class Archive
    attr_reader :captures, :initiations, :receipts, :reports, :experiment_specs

    def initialize(captures:, initiations:, receipts:, reports:, experiment_specs:)
      @captures = captures
      @initiations = initiations
      @receipts = receipts
      @reports = reports
      @experiment_specs = experiment_specs
      validate_capture_uniqueness!
      validate_receipts!
    end

    def capture(id)
      @captures.fetch(id) { raise KeyError, "unknown capture id #{id.inspect}" }
    end

    def initiation(id)
      @initiations.fetch(id) { raise KeyError, "unknown initiation #{id.inspect}" }
    end

    def receipt(id)
      return nil if id.nil?

      @receipts.fetch(id) { raise KeyError, "unknown receipt #{id.inspect}" }
    end

    def report(id)
      @reports.fetch(id) { raise KeyError, "unknown report #{id.inspect}" }
    end

    # The same capture number may be used by exactly one real initiation.
    # Experiment variants carry their own capture ids and are derived from a
    # real capture rather than re-owning it.
    def validate_capture_uniqueness!
      ownership = {}
      @initiations.each_value do |initiation|
        initiation.capture_ids.each do |capture_id|
          owner = ownership[capture_id]
          if owner && owner != initiation.id
            raise CaptureOwnershipConflict,
                  "捕获号 #{capture_id} 同时归属 #{owner} 与 #{initiation.id}，同一捕获号只能由一次真实发起使用"
          end
          ownership[capture_id] = initiation.id
        end
      end

      @captures.each_value do |capture|
        next unless capture.kind == Capture::KIND_EXPERIMENT

        derived = capture.derived_from
        next if derived.nil? || @captures.key?(derived)

        raise CaptureOwnershipConflict, "实验捕获 #{capture.id} 的 derived_from=#{derived} 不存在"
      end

      @ownership = ownership
    end

    def owner_of(capture_id)
      @ownership[capture_id]
    end

    def validate_receipts!
      @receipts.each_value do |receipt|
        raise "签单 #{receipt.id} 签名校验失败" unless receipt.valid?
        capture = @captures[receipt.capture_id]
        raise "签单 #{receipt.id} 指向未知捕获 #{receipt.capture_id}" unless capture
        raise "签单 #{receipt.id} 摘要与捕获正文不一致" if capture.body_sha256 != receipt.body_sha256
      end
    end

    def to_h
      {
        captures: @captures.values.map(&:to_h),
        initiations: @initiations.values.map(&:to_h),
        receipts: @receipts.values.map(&:to_h),
        reports: @reports.values.map(&:to_h),
        experiments: @experiment_specs.map(&:to_h)
      }
    end
  end

  class CaptureOwnershipConflict < StandardError; end

  # Builds the fixed synthetic case described by the work order.
  module Fixture
    ROOT_PACK_BODY = <<~BODY.freeze
      【总站日报合订正文 · ROOT-PACK】
      归档批次：GSB1109-PERSONAL-60099
      接收端：Ruby HTTP 接收端 source.invalid（root 站）
      落档链路：CAP-ROOT-01（POST 303，Location: start）→ CAP-ROOT-02（GET 302，Location: ../pack）→ CAP-ROOT-03（GET 200）
      解析事实：POST https://source.invalid/inbox/start 收到 303 Location: start，库以当前请求 URI https://source.invalid/inbox/start 为基址，经 HTTP::Request#redirect / HTTP::URI#join 得到同一绝对地址的 GET https://source.invalid/inbox/start；该 GET 收到 302 Location: ../pack，再以 https://source.invalid/inbox/start 为基址解析为 https://source.invalid/pack。
      内容标记：ROOT-BODY-60099-ALPHA
      对应签单：RCPT-ROOT（CAP-ROOT-03 / https://source.invalid/pack）
    BODY

    COLD_PACK_BODY = <<~BODY.freeze
      【冷站日报合订正文 · COLD-PACK】
      归档批次：GSB1109-PERSONAL-60099
      接收端：Ruby HTTP 接收端 source.invalid/cold（独立冷采集）
      落档链路：CAP-COLD-01（GET 302，Location: ../pack）→ CAP-COLD-02（GET 200）
      解析事实：独立采集从 https://source.invalid/cold/inbox/start 收到相同的相对引用 ../pack；库以当前请求 URI https://source.invalid/cold/inbox/start 为基址解析，得到 https://source.invalid/cold/pack，而不是 root 站的 https://source.invalid/pack。
      内容标记：COLD-BODY-60099-BETA
      对应签单：RCPT-COLD（CAP-COLD-02 / https://source.invalid/cold/pack）
    BODY

    ALDER_PACK_BODY = <<~BODY.freeze
      【溪站日报合订正文 · ALDER-PACK】
      归档批次：GSB1109-PERSONAL-60099
      接收端：第三台 Ruby HTTP 接收端 alder.invalid
      落档链路：CAP-ALDER-01（GET 302，Location: ../pack）→ CAP-ALDER-02（GET 200）
      解析事实：GET https://alder.invalid/inbox/start 收到 ../pack，以 https://alder.invalid/inbox/start 为基址解析为 https://alder.invalid/pack。
      内容标记：ALDER-BODY-60099-GAMMA
      对应签单：RCPT-ALDER（CAP-ALDER-02 / https://alder.invalid/pack）
    BODY

    def self.captures
      {
        "CAP-ROOT-01" => Capture.new(
          id: "CAP-ROOT-01", receiver: "https://source.invalid", kind: Capture::KIND_REAL,
          status: 303, location: "start", body: nil,
          note: "主样本第一跳：合成 POST /inbox/start 的 See Other；Location 为相对引用 start（RFC3986 合并到 /inbox/ 后仍为 /inbox/start）"
        ),
        "CAP-ROOT-02" => Capture.new(
          id: "CAP-ROOT-02", receiver: "https://source.invalid", kind: Capture::KIND_REAL,
          status: 302, location: "../pack", body: nil,
          note: "对同一绝对地址 https://source.invalid/inbox/start 的 GET 收到的 302；../pack 经基址解析到 /pack"
        ),
        "CAP-ROOT-03" => Capture.new(
          id: "CAP-ROOT-03", receiver: "https://source.invalid", kind: Capture::KIND_REAL,
          status: 200, location: nil, body: ROOT_PACK_BODY,
          note: "root 站最终落档正文 https://source.invalid/pack（ROOT-PACK）"
        ),
        "CAP-COLD-01" => Capture.new(
          id: "CAP-COLD-01", receiver: "https://source.invalid/cold", kind: Capture::KIND_REAL,
          status: 302, location: "../pack", body: nil,
          note: "独立冷采集 https://source.invalid/cold/inbox/start 收到与 root 第二跳相同的 ../pack"
        ),
        "CAP-COLD-02" => Capture.new(
          id: "CAP-COLD-02", receiver: "https://source.invalid/cold", kind: Capture::KIND_REAL,
          status: 200, location: nil, body: COLD_PACK_BODY,
          note: "cold 站最终落档正文 https://source.invalid/cold/pack（COLD-PACK）；索引一度只登记 basename pack"
        ),
        "CAP-ALDER-01" => Capture.new(
          id: "CAP-ALDER-01", receiver: "https://alder.invalid", kind: Capture::KIND_REAL,
          status: 302, location: "../pack", body: nil,
          note: "第三台接收端 alder.invalid 的同形跳转，构成候选请求表中的另一条完整匹配"
        ),
        "CAP-ALDER-02" => Capture.new(
          id: "CAP-ALDER-02", receiver: "https://alder.invalid", kind: Capture::KIND_REAL,
          status: 200, location: nil, body: ALDER_PACK_BODY,
          note: "alder 站最终落档正文 https://alder.invalid/pack（ALDER-PACK）"
        ),
        "EXP-CAP-ROOT-01-302" => Capture.new(
          id: "EXP-CAP-ROOT-01-302", receiver: "https://source.invalid", kind: Capture::KIND_EXPERIMENT,
          status: 302, location: "start", body: nil, derived_from: "CAP-ROOT-01",
          note: "反事实变体：把主样本第一跳状态从 303 换成 302；使用独立捕获号，不重复占用 CAP-ROOT-01"
        )
      }
    end

    def self.routes
      [
        RouteBinding.new(verb: :post, uri: "https://source.invalid/inbox/start", capture_id: "CAP-ROOT-01"),
        RouteBinding.new(verb: :get, uri: "https://source.invalid/inbox/start", capture_id: "CAP-ROOT-02"),
        RouteBinding.new(verb: :get, uri: "https://source.invalid/pack", capture_id: "CAP-ROOT-03"),
        RouteBinding.new(verb: :get, uri: "https://source.invalid/cold/inbox/start", capture_id: "CAP-COLD-01"),
        RouteBinding.new(verb: :get, uri: "https://source.invalid/cold/pack", capture_id: "CAP-COLD-02"),
        RouteBinding.new(verb: :get, uri: "https://alder.invalid/inbox/start", capture_id: "CAP-ALDER-01"),
        RouteBinding.new(verb: :get, uri: "https://alder.invalid/pack", capture_id: "CAP-ALDER-02")
      ]
    end

    def self.initiations
      routes_by_capture = routes.group_by(&:capture_id).transform_values(&:first)

      [
        Initiation.new(
          id: "REQ-ROOT-01",
          label: "主样本：合成 POST 总站入库起点",
          receiver: "https://source.invalid",
          verb: :post,
          uri: "https://source.invalid/inbox/start",
          routes: %w[CAP-ROOT-01 CAP-ROOT-02 CAP-ROOT-03].map { |cid| routes_by_capture[cid] },
          note: "工单指定样本：POST 得 303 Location: start；随后对同一绝对地址发 GET（不是重放 POST）"
        ),
        Initiation.new(
          id: "REQ-COLD-01",
          label: "独立采集：cold 分支 GET 入库起点",
          receiver: "https://source.invalid/cold",
          verb: :get,
          uri: "https://source.invalid/cold/inbox/start",
          routes: %w[CAP-COLD-01 CAP-COLD-02].map { |cid| routes_by_capture[cid] },
          note: "与主样本互不共享捕获号；相同 ../pack 解析到 /cold/pack"
        ),
        Initiation.new(
          id: "REQ-ALDER-01",
          label: "候选请求：第三台接收端 alder GET 入库起点",
          receiver: "https://alder.invalid",
          verb: :get,
          uri: "https://alder.invalid/inbox/start",
          routes: %w[CAP-ALDER-01 CAP-ALDER-02].map { |cid| routes_by_capture[cid] },
          note: "用于制造多条完整匹配落到不同正文的情形；无签单报告不得直接猜"
        )
      ].to_h { |initiation| [initiation.id, initiation] }
    end

    def self.receipts(captures)
      [
        ["RCPT-ROOT", "CAP-ROOT-03", "https://source.invalid/pack"],
        ["RCPT-COLD", "CAP-COLD-02", "https://source.invalid/cold/pack"],
        ["RCPT-ALDER", "CAP-ALDER-02", "https://alder.invalid/pack"]
      ].to_h do |rid, cid, url|
        digest = captures.fetch(cid).body_sha256
        receipt = Receipt.new(
          id: rid, capture_id: cid, final_url: url, body_sha256: digest,
          signer: RECEIPT_SIGNER, signature: nil
        )
        receipt.signature = GSBArchive.sign_receipt(receipt.payload)
        [rid, receipt]
      end
    end

    def self.reports
      {
        "RIBO-01" => DailyReport.new(
          id: "RIBO-01",
          title: "《2026-12-01 总站日报》",
          registered_url: "https://source.invalid/pack",
          claimed_sha256: GSBArchive.sha256(ROOT_PACK_BODY),
          receipt_id: "RCPT-ROOT",
          allowed_initiation_ids: %w[REQ-ROOT-01],
          signed: true,
          note: "登记 URL 为完整绝对地址，签单指向 CAP-ROOT-03"
        ),
        "RIBO-02" => DailyReport.new(
          id: "RIBO-02",
          title: "《2026-12-02 冷站日报》",
          registered_url: "pack",
          claimed_sha256: GSBArchive.sha256(COLD_PACK_BODY),
          receipt_id: "RCPT-COLD",
          allowed_initiation_ids: %w[REQ-ROOT-01 REQ-COLD-01],
          signed: true,
          note: "最终副本登记一度只写 pack；URL 本身无法区分 root 与 cold，靠实际重放链路与已签摘要归属"
        ),
        "RIBO-03" => DailyReport.new(
          id: "RIBO-03",
          title: "《2026-12-03 总站补采日报》",
          registered_url: "pack",
          claimed_sha256: GSBArchive.sha256(ROOT_PACK_BODY),
          receipt_id: "RCPT-ROOT",
          allowed_initiation_ids: %w[REQ-ROOT-01 REQ-COLD-01],
          signed: true,
          note: "同样只登记 pack，但其已签摘要属于 ROOT 正文；与 RIBO-02 的不同签单排除 URL -only 的互换猜配"
        ),
        "RIBO-04" => DailyReport.new(
          id: "RIBO-04",
          title: "《2026-12-04 合订草稿（未签）》",
          registered_url: "pack",
          claimed_sha256: nil,
          receipt_id: nil,
          allowed_initiation_ids: %w[REQ-ROOT-01 REQ-COLD-01 REQ-ALDER-01],
          signed: false,
          note: "只留下 URL 标识，没有可用的已签摘要；三条完整匹配落到三份不同正文，只给前后动作，不直接签"
        )
      }
    end

    # Counterfactual experiments required by the work order: the first hop of
    # the ROOT sample is replayed with status 302 instead of 303.
    def self.experiment_specs(routes_by_capture)
      variant_first = RouteBinding.new(
        verb: :post, uri: "https://source.invalid/inbox/start",
        capture_id: "EXP-CAP-ROOT-01-302"
      )
      root_second = routes_by_capture["CAP-ROOT-02"]
      root_final = routes_by_capture["CAP-ROOT-03"]

      [
        ScenarioSpec.new(
          id: "EXP-STRICT-ROOT-302",
          label: "实验 A：第一跳 303→302，strict=true（库默认）",
          verb: :post,
          uri: "https://source.invalid/inbox/start",
          routes: [variant_first],
          strict: true,
          max_hops: 5,
          real: false,
          note: "strict 下 POST 遇到 302 属于 STRICT_SENSITIVE_CODES + UNSAFE_VERBS，Redirector 抛 StateError，不发那个 GET"
        ),
        ScenarioSpec.new(
          id: "EXP-LAX-ROOT-302",
          label: "实验 B：第一跳 303→302，strict=false 重放",
          verb: :post,
          uri: "https://source.invalid/inbox/start",
          routes: [variant_first, root_second, root_final],
          strict: false,
          max_hops: 5,
          real: false,
          note: "非 strict 允许跟随：POST 被降级为 GET 到同一绝对地址，随后走完 ../pack → /pack"
        )
      ]
    end

    def self.build
      capture_set = self.captures
      routes_by_capture = routes.group_by(&:capture_id).transform_values(&:first)
      Archive.new(
        captures: capture_set,
        initiations: initiations,
        receipts: receipts(capture_set),
        reports: reports,
        experiment_specs: experiment_specs(routes_by_capture)
      )
    end
  end

  # A replay scenario that is not one of the real initiations (counterfactual
  # experiment). Same shape as Initiation for the replay driver.
  ScenarioSpec = Struct.new(
    :id, :label, :verb, :uri, :routes, :strict, :max_hops, :real, :note,
    keyword_init: true
  ) do
    def to_h
      {
        id: id, label: label, initial_method: verb.to_s.upcase, initial_uri: uri,
        strict: strict, max_hops: max_hops, real: real,
        route_capture_chain: routes.map(&:capture_id), note: note
      }
    end
  end
end
