-- A: one guarded row. pg_sleep(:delay) keeps the row lock held longer, emulating a slow flush.
BEGIN;
WITH taken AS (
    UPDATE inventory.stock_pools SET available = available - 1, held = held + 1
     WHERE drop_id = :drop::uuid AND available >= 1
 RETURNING drop_id
)
INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
SELECT gen_random_uuid(), drop_id, 1, 'active', clock_timestamp() + interval '10 minutes' FROM taken;
SELECT pg_sleep(:delay);
END;
