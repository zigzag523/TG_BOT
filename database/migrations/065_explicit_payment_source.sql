-- Prior paid_at_verified flags did not record source provenance. Preserve the
-- old timestamp for history but do not treat it as evidence of payment.
ALTER TABLE deals ADD COLUMN paid_at_source TEXT
    CHECK (paid_at_source IS NULL OR paid_at_source = 'explicit_paid_at');
UPDATE deals SET paid_at_verified=0 WHERE paid_at_verified=1 AND paid_at_source IS NULL;
