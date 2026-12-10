class ReceiptManifestItem < ActiveRecord::Base
  include AASM

  aasm receipt_manifest: { key: :original_number } do
    state :waiting, initial: true
    state :staged
    state :indexed

    event :stage do
      transitions from: :waiting, to: :staged
    end

    event :index do
      transitions from: :staged, to: :indexed
    end

    event :unstage do
      transitions from: :staged, to: :waiting
    end
  end
end
