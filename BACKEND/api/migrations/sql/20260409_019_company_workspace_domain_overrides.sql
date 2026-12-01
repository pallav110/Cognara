ALTER TABLE organization_onboarding_profiles
    ADD COLUMN staging_workspace_domain VARCHAR(255) NULL,
    ADD COLUMN production_workspace_domain VARCHAR(255) NULL;

ALTER TABLE organization_onboarding_profiles
    ADD UNIQUE KEY uq_organization_onboarding_profiles_staging_workspace_domain (staging_workspace_domain),
    ADD UNIQUE KEY uq_organization_onboarding_profiles_production_workspace_domain (production_workspace_domain);

UPDATE organization_onboarding_profiles
SET
    subdomain = COALESCE(NULLIF(subdomain, ''), 'maven'),
    staging_workspace_domain = 'beta-maven.spxbi.ai',
    production_workspace_domain = 'maven.spxbi.ai'
WHERE company_code = 'MAVEN';

UPDATE organization_onboarding_profiles
SET
    subdomain = COALESCE(NULLIF(subdomain, ''), 'tres'),
    staging_workspace_domain = 'beta-tres.spxbi.ai',
    production_workspace_domain = 'tres.spxbi.ai'
WHERE company_code = 'TRES';
