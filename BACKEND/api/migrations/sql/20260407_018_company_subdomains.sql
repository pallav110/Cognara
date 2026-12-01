ALTER TABLE organization_onboarding_profiles
    ADD COLUMN subdomain VARCHAR(100) NULL AFTER company_code;

UPDATE organization_onboarding_profiles
SET subdomain = LOWER(
    REPLACE(
        REPLACE(
            REPLACE(TRIM(company_code), ' ', '-'),
            '_',
            '-'
        ),
        '.',
        '-'
    )
)
WHERE (subdomain IS NULL OR subdomain = '')
  AND company_code IS NOT NULL
  AND TRIM(company_code) <> '';

CREATE UNIQUE INDEX uq_organization_onboarding_profiles_subdomain
    ON organization_onboarding_profiles (subdomain);
