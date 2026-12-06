-- Estado replicado: cada coordinador aplica las mismas órdenes y obtiene las
-- mismas filas. La hora la pone la orden (la del líder al proponerla), no el
-- reloj de cada nodo al aplicar.

-- Hora de la orden que se está aplicando; fuera de una orden, la del reloj.
-- set_config(..., true) solo vale hasta el final de la transacción.
CREATE FUNCTION tm_now() RETURNS TIMESTAMPTZ LANGUAGE sql STABLE AS $$
    SELECT COALESCE(NULLIF(current_setting('tm.now', true), '')::timestamptz,
                    CURRENT_TIMESTAMP)
$$;

ALTER TABLE tournaments ALTER COLUMN created_at SET DEFAULT tm_now();
ALTER TABLE matches ALTER COLUMN created_at SET DEFAULT tm_now();
ALTER TABLE attempts ALTER COLUMN created_at SET DEFAULT tm_now();
ALTER TABLE domain_events ALTER COLUMN occurred_at SET DEFAULT tm_now();
ALTER TABLE artifacts ALTER COLUMN created_at SET DEFAULT tm_now();
ALTER TABLE idempotency_keys ALTER COLUMN created_at SET DEFAULT tm_now();

-- Los bytes del bot viajan en el log y se guardan junto a su hash.
ALTER TABLE artifacts ADD COLUMN content BYTEA;
