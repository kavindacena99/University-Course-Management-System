ALTER TABLE users DROP CONSTRAINT chk_users_requested_role;
ALTER TABLE users DROP COLUMN requested_role;
ALTER TABLE users DROP COLUMN credentials_staged;
