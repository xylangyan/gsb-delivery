require 'concurrent/promises/batch_reconciler'

RSpec.describe Concurrent::Promises::BatchReconciler do

  let(:reconciler) { described_class.new(autostart: :none) }

  def read(version, state = nil)
    reconciler.register_read(version)
  end

  def manifest(version, a:, b:, c:, d:)
    {version: version, a: a, b: b, c: c, d: d}
  end

  it 'settles on the primary route only when A and D pass' do
    a = read(:a)
    b = read(:b)
    c = read(:c)
    d = read(:d)
    result = reconciler.register(:batch, manifest(1, a: a, b: b, c: c, d: d))

    b.fulfill
    c.fulfill
    d.fulfill
    expect(result).not_to be_resolved

    a.fulfill
    expect(result.value!).to eq([:a, :d])
    expect(result.value!.manifest_version).to eq 1
    expect(result.value!.batch_id).to eq :batch
    expect(result).to be_fulfilled
  end

  it 'falls back to B+C+D only after A rejects' do
    a = read(:a)
    b = read(:b)
    c = read(:c)
    d = read(:d)
    result = reconciler.register(:batch, manifest(1, a: a, b: b, c: c, d: d))

    b.fulfill
    c.fulfill
    d.fulfill
    expect(result).not_to be_resolved

    a.reject
    expect(result.value!).to eq([:b, :c, :d])
  end

  it 'closes immediately with a reason when D rejects' do
    a = read(:a)
    b = read(:b)
    c = read(:c)
    d = read(:d)
    result = reconciler.register(:batch, manifest(1, a: a, b: b, c: c, d: d))

    d.reject
    expect(result).to be_rejected
    expect(result.value).to be_a(described_class::Result)
    expect(result.value.reason).to eq :d_rejected
    expect(result.value.files).to eq [:d]
  end

  it 'closes when A rejected and the backup path is impossible' do
    a = read(:a)
    b = read(:b)
    c = read(:c)
    d = read(:d)
    result = reconciler.register(:batch, manifest(1, a: a, b: b, c: c, d: d))

    a.reject
    b.fulfill
    c.reject
    expect(result).to be_rejected
    expect(result.value.reason).to eq :both_paths_failed
  end

  it 'shares reads with equal mirror, path and revision and starts them once' do
    starts = 0
    shared = reconciler.register_read(mirror: 'm', path: 'p', revision: 7) { starts += 1; true }
    same   = reconciler.register_read(mirror: 'm', path: 'p', revision: 7) { starts += 1; true }

    expect(same).to be(shared)
    reconciler.register(:one, version: 1, a: shared, b: :b1, c: :c1, d: :d1)
    reconciler.register(:two, version: 1, a: shared, b: :b2, c: :c2, d: :d2)

    shared.start
    expect(starts).to eq 1
  end

  it 'reuses reads across corrections and keeps the original future' do
    a = read(:a1)
    b = read(:b1)
    c7 = read(:c7)
    d = read(:d1)
    future = reconciler.register(:batch, manifest(1, a: a, b: b, c: c7, d: d))

    expect(reconciler.manifest_version(:batch)).to eq 1
    expect(reconciler.reconcile(:batch => [1, manifest(2, a: :a2, b: :b2, c: :c7, d: :d2)])).to be true
    expect(reconciler.manifest_version(:batch)).to eq 2
    expect(reconciler.future(:batch)).to be(future)
    expect(c7).not_to be_withdrawn
  end

  it 'performs the correction atomically and leaves all batches untouched on conflict' do
    a1 = read(:a1)
    a2 = read(:a2)
    future1 = reconciler.register(:one, manifest(1, a: a1, b: :b1, c: :c1, d: :d1))
    future2 = reconciler.register(:two, manifest(1, a: a2, b: :b2, c: :c2, d: :d2))

    expect(reconciler.reconcile(
               :one => [1, manifest(2, a: :a1n, b: :b1n, c: :c1n, d: :d1n)],
               :two => [9, manifest(2, a: :a2n, b: :b2n, c: :c2n, d: :d2n)]
           )).to be false

    expect(reconciler.manifest_version(:one)).to eq 1
    expect(reconciler.manifest_version(:two)).to eq 1
    expect(reconciler.future(:one)).to be(future1)
    expect(reconciler.future(:two)).to be(future2)
  end

  it 'rejects the correction when any batch has already settled' do
    d = read(:d1)
    settled = reconciler.register(:one, manifest(1, a: :a1, b: :b1, c: :c1, d: d))
    d.reject

    expect(settled).to be_rejected
    other = reconciler.register(:two, manifest(1, a: :a2, b: :b2, c: :c2, d: :d2))

    expect(reconciler.reconcile(
               :one => [1, manifest(2, a: :a1n, b: :b1n, c: :c1n, d: :d1n)],
               :two => [1, manifest(2, a: :a2n, b: :b2n, c: :c2n, d: :d2n)]
           )).to be false

    expect(reconciler.manifest_version(:two)).to eq 1
    expect(reconciler.future(:two)).to be(other)
  end

  it 'withdraws an unused read which has not started' do
    exclusive = read(:b_exclusive)
    future = reconciler.register(:one, manifest(1, a: :a1, b: exclusive, c: :c1, d: :d1))

    expect(reconciler.reconcile(
               :one => [1, manifest(2, a: :a1, b: :b2, c: :c1, d: :d1)]
           )).to be true

    expect(exclusive).to be_withdrawn
    expect(future).not_to be_resolved
  end

  it 'lets a started read finish naturally when it is no longer needed' do
    exclusive = read(:b_exclusive)
    reconciler.register(:one, manifest(1, a: :a1, b: exclusive, c: :c1, d: :d1))
    exclusive.start

    reconciler.reconcile(:one => [1, manifest(2, a: :a1, b: :b2, c: :c1, d: :d1)])

    expect(exclusive).not_to be_withdrawn
    expect(exclusive).to be_started
    expect(exclusive.fulfill).to be true
  end

  context 'the 甲/乙 scenario from the task' do
    let(:starts) { Hash.new(0) }
    let(:c7) { reconciler.register_read(:c7) { starts[:c7] += 1; true } }
    let(:c8) { reconciler.register_read(:c8) { starts[:c8] += 1; true } }
    let(:j_old_a) { reconciler.register_read(:j_old_a) { starts[:j_old_a] += 1; true } }
    let(:j_old_d) { reconciler.register_read(:j_old_d) }
    let(:j_old_exclusive_b) { reconciler.register_read(:j_old_exclusive_b) { starts[:exclusive] += 1; true } }
    let(:j_new_a) { reconciler.register_read(:j_new_a) }
    let(:j_new_b) { reconciler.register_read(:j_new_b) }
    let(:j_new_d) { reconciler.register_read(:j_new_d) }
    let(:y_new_a) { reconciler.register_read(:y_new_a) }
    let(:y_new_b) { reconciler.register_read(:y_new_b) }
    let(:y_new_d) { reconciler.register_read(:y_new_d) }

    let!(:jia) do
      reconciler.register(:jia, manifest(1, a: j_old_a, b: j_old_exclusive_b, c: c7, d: j_old_d))
    end

    let!(:yi) do
      reconciler.register(:yi, manifest(1, a: :y_old_a, b: :y_old_b, c: c8, d: :y_old_d))
    end

    it 'corrects both batches, shares C7/C8, withdraws the exclusive read and preserves futures' do
      c7.start
      j_old_a.start

      expect(reconciler.reconcile(
                 :jia => [1, manifest(2, a: j_new_a, b: j_new_b, c: c8, d: j_new_d)],
                 :yi  => [1, manifest(2, a: y_new_a, b: y_new_b, c: c7, d: y_new_d)]
             )).to be true

      expect(j_old_exclusive_b).to be_withdrawn
      expect(starts[:exclusive]).to eq 0

      j_new_b.fulfill
      j_new_d.fulfill
      y_new_b.fulfill
      y_new_d.fulfill
      y_new_a.reject

      c8.start
      c8.fulfill
      j_old_a.fulfill

      expect(yi).to be_fulfilled
      expect(yi.value!).to eq([:b, :c, :d])
      expect(yi.value!.manifest_version).to eq 2
      expect(jia).not_to be_resolved

      c7.fulfill

      expect(jia).not_to be_resolved
      j_new_a.fulfill
      expect(jia.value!).to eq([:a, :d])
      expect(jia.value!.manifest_version).to eq 2

      expect(starts[:c7]).to eq 1
      expect(starts[:c8]).to eq 1
    end

    it 'settles 甲 on the backup route when new A rejects' do
      c7.start
      j_old_a.start

      reconciler.reconcile(
          :jia => [1, manifest(2, a: j_new_a, b: j_new_b, c: c8, d: j_new_d)],
          :yi  => [1, manifest(2, a: y_new_a, b: y_new_b, c: c7, d: y_new_d)]
      )

      j_new_b.fulfill
      j_new_d.fulfill
      y_new_b.fulfill
      y_new_d.fulfill
      y_new_a.reject

      c8.start
      c8.fulfill
      j_old_a.fulfill
      c7.fulfill

      expect(yi.value!).to eq([:b, :c, :d])
      expect(jia).not_to be_resolved

      j_new_a.reject
      expect(jia.value!).to eq([:b, :c, :d])
      expect(jia.value!.manifest_version).to eq 2
    end
  end

  it 'leaves zip_futures unchanged' do
    a = Concurrent::Promises.resolvable_future
    b = Concurrent::Promises.resolvable_future
    zipped = Concurrent::Promises.zip_futures(a, b)
    b.fulfill(2)
    a.fulfill(1)
    expect(zipped.value!).to eq([1, 2])
  end
end
