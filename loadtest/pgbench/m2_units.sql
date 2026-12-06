-- C: row-per-unit with SKIP LOCKED (same SQL shape as postgres_units.py CLAIM + hold insert).
BEGIN;
WITH picked AS (
    SELECT unit_no FROM inventory.stock_units
     WHERE drop_id = :drop::uuid AND state = 'available'
     LIMIT 1 FOR UPDATE SKIP LOCKED
), hid AS (SELECT gen_random_uuid() AS id), taken AS (
    UPDATE inventory.stock_units u SET state = 'held', hold_id = (SELECT id FROM hid)
      FROM picked WHERE u.drop_id = :drop::uuid AND u.unit_no = picked.unit_no
 RETURNING u.hold_id
)
INSERT INTO inventory.holds (hold_id, drop_id, qty, state, lease_until)
SELECT hold_id, :drop::uuid, 1, 'active', clock_timestamp() + interval '10 minutes' FROM taken;
SELECT pg_sleep(:delay);
END;
