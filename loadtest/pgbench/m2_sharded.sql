-- B: the sharded fast path (same SQL shape as postgres_sharded.py FAST_HOLD).
BEGIN;
WITH taken AS (
    UPDATE inventory.stock_shards s SET available = s.available - 1, held = s.held + 1
     WHERE s.drop_id = :drop::uuid
       AND s.shard = (SELECT shard FROM inventory.stock_shards
                       WHERE drop_id = :drop::uuid AND available >= 1 ORDER BY random() LIMIT 1)
       AND s.available >= 1
 RETURNING s.shard
), h AS (
    INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
    SELECT gen_random_uuid(), :drop::uuid, 1, 'active', clock_timestamp() + interval '10 minutes'
      FROM taken
    RETURNING hold_id
)
INSERT INTO inventory.hold_allocations (hold_id, shard, qty)
SELECT h.hold_id, taken.shard, 1 FROM h, taken;
SELECT pg_sleep(:delay);
END;
