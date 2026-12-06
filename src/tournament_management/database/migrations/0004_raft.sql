-- Estado persistente de Raft de este nodo. Lo escribe solo el paquete de
-- consenso y cada cambio se confirma en disco antes de responder a otro nodo.

-- Término actual y voto dado en ese término: una sola fila.
CREATE TABLE raft_state (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    current_term BIGINT NOT NULL DEFAULT 0 CHECK (current_term >= 0),
    voted_for TEXT
);
INSERT INTO raft_state DEFAULT VALUES;

-- Log de órdenes, no de filas. Los bytes de un bot (etapa 2) van aparte del JSON.
CREATE TABLE raft_log (
    log_index BIGINT PRIMARY KEY CHECK (log_index > 0),
    term BIGINT NOT NULL CHECK (term > 0),
    command JSONB NOT NULL,
    blob BYTEA
);

-- Última entrada aplicada. Va aparte de raft_state para que aplicar no bloquee
-- la fila que se escribe al votar o cambiar de término.
CREATE TABLE raft_applied (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    last_applied BIGINT NOT NULL DEFAULT 0 CHECK (last_applied >= 0)
);
INSERT INTO raft_applied DEFAULT VALUES;
