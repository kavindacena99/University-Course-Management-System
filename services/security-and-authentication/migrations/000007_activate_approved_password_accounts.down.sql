-- Activation is irreversible account state; rolling back code must not
-- silently deactivate users whose password was already approved.
SELECT 1;
