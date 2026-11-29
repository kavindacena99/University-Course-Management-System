-- Accounts approved under the earlier password-at-registration flow already
-- have a password hash, but were left waiting for an email activation token.
-- Admin approval is now the final gate for such accounts.
WITH activated AS (
    UPDATE auth_users AS u
    SET activated_at = NOW(), updated_at = NOW()
    WHERE u.registration_status = 'approved'
      AND u.disabled = FALSE
      AND u.activated_at IS NULL
      AND NULLIF(u.password_hash, '') IS NOT NULL
      AND EXISTS (SELECT 1 FROM auth_user_roles AS r WHERE r.user_id = u.user_id)
    RETURNING u.user_id
)
DELETE FROM auth_action_tokens AS t
USING activated AS a
WHERE t.user_id = a.user_id
  AND t.purpose = 'activation'
  AND t.used_at IS NULL;
