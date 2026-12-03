CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL DEFAULT '',
  login_type TEXT NOT NULL DEFAULT 'email_otp',
  password TEXT NOT NULL DEFAULT '',
  totp_secret TEXT NOT NULL DEFAULT '',
  totp_url TEXT NOT NULL DEFAULT '',
  verify_url TEXT NOT NULL DEFAULT '',
  region_hint TEXT NOT NULL DEFAULT '',
  login_notes TEXT NOT NULL DEFAULT '',
  remark TEXT NOT NULL DEFAULT '',
  color TEXT NOT NULL DEFAULT '',
  starred INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  ok INTEGER,
  note TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL DEFAULT 0,
  last_used REAL,
  last_keepalive INTEGER,
  checked_at INTEGER,
  synced_at INTEGER,
  use_count INTEGER NOT NULL DEFAULT 0,
  expires_at INTEGER,
  expiry_anchor INTEGER,
  cookies_json TEXT NOT NULL DEFAULT '{}',
  cookies_exp_json TEXT NOT NULL DEFAULT '{}',
  proxy_json TEXT NOT NULL DEFAULT '{}',
  proxy_status_json TEXT NOT NULL DEFAULT '{}',
  quota_json TEXT NOT NULL DEFAULT '{}',
  invite_json TEXT NOT NULL DEFAULT '{}',
  session_meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_accounts_email ON accounts(email);

CREATE TABLE IF NOT EXISTS kv_settings (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL DEFAULT '{}'
);
