ALTER TABLE users ADD COLUMN requested_role VARCHAR(16);
ALTER TABLE users ADD COLUMN credentials_staged BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE users ADD CONSTRAINT chk_users_requested_role
    CHECK (requested_role IS NULL OR requested_role IN ('STUDENT', 'LECTURER'));
