-- =============================================================================
-- Migration 047 -- Add has_onboarded column to organization onboarding profiles
-- Date: 2026-07-08
-- =============================================================================
--
-- Adds the has_onboarded field to the organization_onboarding_profiles table
-- to track whether a company has completed its initial onboarding process.

ALTER TABLE organization_onboarding_profiles ADD COLUMN has_onboarded INT NOT NULL DEFAULT 0;
