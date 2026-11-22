-- ============================================================
-- 23 November 2026: separate hotel, restaurant and event details
-- Run once. Adds columns only; existing rows keep their data and
-- the new columns start empty.
-- ============================================================

USE resqmeal_db;

ALTER TABLE donor_applications
    ADD COLUMN hotel_category VARCHAR(20) NULL AFTER food_service_since_year,
    ADD COLUMN room_count INT UNSIGNED NULL AFTER hotel_category,
    ADD COLUMN banquet_capacity INT UNSIGNED NULL AFTER room_count,
    ADD COLUMN cuisine_type VARCHAR(150) NULL AFTER banquet_capacity,
    ADD COLUMN seating_capacity INT UNSIGNED NULL AFTER cuisine_type,
    ADD COLUMN service_type VARCHAR(20) NULL AFTER seating_capacity,
    ADD COLUMN fssai_license_number VARCHAR(14) NULL AFTER service_type,
    ADD COLUMN event_start_time TIME NULL AFTER event_date,
    ADD COLUMN event_end_time TIME NULL AFTER event_start_time,
    ADD COLUMN expected_guests INT UNSIGNED NULL AFTER event_end_time;
