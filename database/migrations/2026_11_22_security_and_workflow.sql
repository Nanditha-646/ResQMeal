-- ============================================================
-- 22 November 2026: security and workflow changes
-- Safe to run more than once. Adds tables only; no data changes.
-- ============================================================

USE resqmeal_db;


-- One-time codes for event registration, account activation,
-- application access and Admin two-step login. Codes are hashed.
CREATE TABLE IF NOT EXISTS otp_challenges (
    otp_challenge_id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,

    purpose VARCHAR(40) NOT NULL,

    subject_id BIGINT UNSIGNED NOT NULL,

    phone VARCHAR(20) NOT NULL,

    code_hash VARCHAR(255) NOT NULL,

    attempts INT UNSIGNED NOT NULL DEFAULT 0,

    status ENUM(
        'PENDING',
        'USED',
        'REPLACED',
        'EXPIRED',
        'LOCKED'
    ) NOT NULL DEFAULT 'PENDING',

    expires_at DATETIME NOT NULL,

    used_at DATETIME NULL,

    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,

    INDEX idx_otp_subject (purpose, subject_id, status)
) ENGINE=InnoDB;


-- Failed login attempts, used to lock an account for 15 minutes
-- after 5 failures.
CREATE TABLE IF NOT EXISTS login_failures (
    identifier VARCHAR(190) PRIMARY KEY,

    failures INT UNSIGNED NOT NULL DEFAULT 0,

    locked_until DATETIME NULL,

    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;


-- In-app NGO notifications. The application used to create this table
-- during requests, which committed transactions early.
CREATE TABLE IF NOT EXISTS ngo_notifications (
    notification_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    ngo_id BIGINT UNSIGNED NOT NULL,
    notification_type VARCHAR(60) NOT NULL DEFAULT 'GENERAL',
    title VARCHAR(180) NOT NULL,
    message TEXT NOT NULL,
    related_match_id BIGINT UNSIGNED NULL,
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at DATETIME NULL,
    INDEX idx_ngo_notifications_owner (ngo_id, is_read, created_at),
    INDEX idx_ngo_notifications_match (related_match_id)
) ENGINE=InnoDB;
