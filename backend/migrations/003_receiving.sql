CREATE TABLE IF NOT EXISTS receive_rounds (
    code VARCHAR(40) PRIMARY KEY,
    chest VARCHAR(50) NOT NULL,
    site VARCHAR(100) NOT NULL,
    quota INTEGER NOT NULL CHECK (quota BETWEEN 1 AND 99),
    state VARCHAR(8) NOT NULL CHECK (state IN ('open','closed')),
    request_id VARCHAR(64) UNIQUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS receive_items (
    round_code VARCHAR(40) NOT NULL,
    cast_code VARCHAR(30) NOT NULL,
    slot_code VARCHAR(30),
    clearance_mm DOUBLE NOT NULL,
    risk DOUBLE,
    risk_rank INTEGER NOT NULL,
    claimed BOOLEAN NOT NULL DEFAULT FALSE,
    counted BOOLEAN NOT NULL DEFAULT FALSE,
    origin VARCHAR(12) CHECK (origin IN ('planned','claimed','incidental')),
    outcome VARCHAR(8) CHECK (outcome IN ('intact','scuffed')),
    request_id VARCHAR(64),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (round_code, cast_code),
    UNIQUE (round_code, request_id),
    FOREIGN KEY (round_code) REFERENCES receive_rounds(code),
    FOREIGN KEY (cast_code) REFERENCES teaching_casts(code),
    FOREIGN KEY (slot_code) REFERENCES foam_slots(code)
);
