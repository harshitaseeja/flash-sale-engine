-- Pessimistic: lock the pool row, decide, update, insert, commit (as postgres_read_decide_write
-- with Control.ROW_LOCKS, minus the Python think time between statements).
BEGIN;
SELECT available, held FROM inventory.stock_pools WHERE drop_id = :drop::uuid FOR UPDATE;
UPDATE inventory.stock_pools SET available = available - 1, held = held + 1
 WHERE drop_id = :drop::uuid;
INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
VALUES (gen_random_uuid(), :drop::uuid, 1, 'active', clock_timestamp() + interval '10 minutes');
END;
