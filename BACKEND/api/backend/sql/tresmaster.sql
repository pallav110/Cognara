CREATE TABLE `account` (
  `account_id` char(36) NOT NULL,
  `first_name` varchar(255) DEFAULT NULL,
  `middle_name` varchar(255) DEFAULT NULL,
  `last_name` varchar(255) DEFAULT NULL,
  `email` varchar(255) DEFAULT NULL,
  `phone_number` varchar(255) DEFAULT NULL,
  `role` varchar(255) DEFAULT NULL,
  `company_name` varchar(255) DEFAULT NULL,
  `identification_number` varchar(255) DEFAULT NULL,
  `organization_tin` varchar(255) DEFAULT NULL,
  `organization_type` varchar(255) DEFAULT NULL,
  `device_id` varchar(255) DEFAULT NULL,
  `device_token` text,
  `is_email_verified` bit(1) DEFAULT NULL,
  `is_phone_number_verified` bit(1) DEFAULT NULL,
  `is_insight_verified` bit(1) DEFAULT NULL,
  `is_active` bit(1) DEFAULT NULL,
  `is_mfa_enabled` bit(1) NOT NULL DEFAULT b'0',
  `is_qr_scanned` bit(1) NOT NULL DEFAULT b'0',
  `mfa_secret` varchar(255) DEFAULT NULL,
  `is_account_soft_deleted` bit(1) NOT NULL DEFAULT b'0',
  `soft_deleted_ts` datetime(6) DEFAULT NULL,
  `account_deletion_transaction_id` bigint DEFAULT NULL,
  `onboarding_ts` datetime(6) DEFAULT NULL,
  `old_email` varchar(100) DEFAULT NULL,
  `email_changed_ts` datetime(6) DEFAULT NULL,
  `profile_pic_url` text,
  `extension` varchar(255) DEFAULT NULL,
  `user_time_zone` varchar(255) DEFAULT NULL,
  `staff_id` varchar(36) DEFAULT NULL,
  `parent_account_id` varchar(36) DEFAULT NULL,
  `member_card_generation_attempt_ts` datetime(6) DEFAULT NULL,
  `is_member_card_generation_successful` tinyint(1) DEFAULT '0',
  `created_by` varchar(255) DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `is_migrated_account` tinyint(1) DEFAULT '0',
  `is_account_permanent_deleted` tinyint(1) DEFAULT '0',
  `permanent_deleted_ts` timestamp NULL DEFAULT NULL,
  `previous_account_id` varchar(50) DEFAULT NULL,
  `next_account_id` varchar(50) DEFAULT NULL,
  `previous_parent_account_id` varchar(50) DEFAULT NULL,
  `was_soft_deleted_before_parent` tinyint(1) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `accumulator`
--

CREATE TABLE `accumulator` (
  `id` int NOT NULL,
  `member_id` char(36) NOT NULL,
  `eligibility_id` int NOT NULL,
  `member_number` varchar(255) DEFAULT NULL,
  `group_number` varchar(255) DEFAULT NULL,
  `family_indicator` varchar(255) NOT NULL,
  `network_tier` enum('IN','OUT') DEFAULT NULL,
  `record_type` varchar(255) DEFAULT NULL,
  `current_amount` double DEFAULT NULL,
  `insurance_type` varchar(255) DEFAULT NULL,
  `max_amount` double DEFAULT NULL,
  `payer_name` varchar(255) DEFAULT NULL,
  `person_number` varchar(255) DEFAULT NULL,
  `plan_id` varchar(255) DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `agency_details`
--

CREATE TABLE `agency_details` (
  `agency_id` char(36) NOT NULL,
  `agency_name` varchar(150) NOT NULL,
  `identification_number` varchar(50) DEFAULT NULL,
  `agency_number` varchar(25) DEFAULT NULL,
  `location` varchar(25) DEFAULT NULL,
  `region` varchar(100) DEFAULT NULL,
  `street_address` varchar(255) DEFAULT NULL,
  `city` varchar(100) DEFAULT NULL,
  `state` varchar(25) DEFAULT NULL,
  `zip_code` varchar(10) DEFAULT NULL,
  `tax_id` varchar(15) DEFAULT NULL,
  `parent_agency_number` varchar(150) DEFAULT NULL,
  `parent_agency_id` char(36) DEFAULT NULL,
  `created_by` varchar(100) DEFAULT NULL,
  `created_ts` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'Creation Timestamp',
  `updated_by` varchar(100) DEFAULT NULL,
  `updated_ts` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT 'Last Update Timestamp'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `broker_details`
--

CREATE TABLE `broker_details` (
  `broker_id` char(36) NOT NULL,
  `broker_number` int DEFAULT NULL,
  `full_name` varchar(150) DEFAULT NULL,
  `bin_number` varchar(25) NOT NULL,
  `agency_id` char(36) DEFAULT NULL,
  `title` varchar(50) DEFAULT NULL,
  `email` varchar(75) DEFAULT NULL,
  `main_phone` varchar(50) DEFAULT NULL,
  `mobile_phone` varchar(50) DEFAULT NULL,
  `fax` varchar(20) DEFAULT NULL,
  `street_address` varchar(255) DEFAULT NULL,
  `city` varchar(255) DEFAULT NULL,
  `state` varchar(50) DEFAULT NULL,
  `zip_code` varchar(20) DEFAULT NULL,
  `tax_id` varchar(50) DEFAULT NULL,
  `parent_broker_id` char(36) DEFAULT NULL,
  `is_panel_access_granted` tinyint(1) DEFAULT '0',
  `panel_access_granted_ts` datetime(6) DEFAULT NULL,
  `is_active` tinyint(1) DEFAULT '0',
  `internal_created_ts` datetime(6) DEFAULT NULL,
  `internal_created_by` varchar(100) DEFAULT NULL,
  `internal_updated_ts` datetime(6) DEFAULT NULL,
  `internal_updated_by` varchar(100) DEFAULT NULL,
  `external_created_ts` datetime(6) DEFAULT NULL,
  `external_created_by` varchar(100) DEFAULT NULL,
  `external_updated_ts` datetime(6) DEFAULT NULL,
  `external_updated_by` varchar(100) DEFAULT NULL,
  `created_by_internal` tinyint(1) DEFAULT NULL,
  `created_by` varchar(100) DEFAULT NULL,
  `created_ts` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'Creation Timestamp',
  `updated_by` varchar(100) DEFAULT NULL,
  `updated_ts` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT 'Last Update Timestamp'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `broker_employer_mapping`
--

CREATE TABLE `broker_employer_mapping` (
  `broker_id` char(36) NOT NULL,
  `group_number` varchar(25) NOT NULL,
  `hierarchy` enum('LEAD_BROKER','SUB_BROKER') NOT NULL,
  `is_active` tinyint(1) DEFAULT '0',
  `broker_assigned_ts` datetime(6) DEFAULT NULL,
  `broker_removed_ts` datetime(6) DEFAULT NULL,
  `permissions` json DEFAULT NULL,
  `added_by_broker` varchar(100) DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `claim`
--

CREATE TABLE `claim` (
  `claim_number` varchar(255) NOT NULL,
  `member_id` char(36) NOT NULL,
  `eligibility_id` int NOT NULL,
  `group_number` varchar(255) DEFAULT NULL,
  `member_number` varchar(255) DEFAULT NULL,
  `insurance_type` enum('DENTAL','MEDICAL','VISION') DEFAULT NULL,
  `product` varchar(25) DEFAULT NULL,
  `claim_status` varchar(255) DEFAULT NULL,
  `claim_type` varchar(255) DEFAULT NULL,
  `billed_amount` double DEFAULT NULL,
  `paid_amount` double DEFAULT NULL,
  `paid_date` date DEFAULT NULL,
  `payer_adjustment_type` varchar(255) DEFAULT NULL,
  `payer_name` varchar(255) DEFAULT NULL,
  `payer_prior_claim_number` varchar(255) DEFAULT NULL,
  `person_number` varchar(255) DEFAULT NULL,
  `place_of_service` varchar(255) DEFAULT NULL,
  `principal_diagnosis_code` varchar(255) DEFAULT NULL,
  `principal_procedure_code` varchar(255) DEFAULT NULL,
  `principal_procedure_date` varchar(255) DEFAULT NULL,
  `provider_account_number` varchar(255) DEFAULT NULL,
  `provider_claim_number` varchar(255) DEFAULT NULL,
  `service_from_date` date DEFAULT NULL,
  `service_to_date` date DEFAULT NULL,
  `notes` longtext,
  `is_billing_prov_npi_present` bit(1) DEFAULT NULL,
  `is_rendering_prov_npi_present` bit(1) DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `anesthesia_minutes` varchar(255) DEFAULT NULL,
  `co_insurance_amount` double DEFAULT NULL,
  `co_insurance_percent` double DEFAULT NULL,
  `co_pay_amount` double DEFAULT NULL,
  `cob_amount` double DEFAULT NULL,
  `covered_amount` double DEFAULT NULL,
  `days` int DEFAULT NULL,
  `deductible_amount` double DEFAULT NULL,
  `denied_amount` double DEFAULT NULL,
  `discount_amount` double DEFAULT NULL,
  `drug_ndc` varchar(255) DEFAULT NULL,
  `drug_quantity` double DEFAULT NULL,
  `drug_unit_of_measure` varchar(255) DEFAULT NULL,
  `other_adjustment_amount` double DEFAULT NULL,
  `other_adjustment_reason_code` varchar(255) DEFAULT NULL,
  `other_diagnosis_code_1` varchar(255) DEFAULT NULL,
  `other_diagnosis_code_2` varchar(255) DEFAULT NULL,
  `other_diagnosis_code_3` varchar(255) DEFAULT NULL,
  `out_of_pocket_amount` double DEFAULT NULL,
  `payer_paid_amount` double DEFAULT NULL,
  `pharmacy_prescription_number` varchar(255) DEFAULT NULL,
  `primary_diagnosis_code` varchar(255) DEFAULT NULL,
  `prior_authorization_code` varchar(255) DEFAULT NULL,
  `procedure_code` varchar(255) DEFAULT NULL,
  `procedure_code_description` varchar(255) DEFAULT NULL,
  `procedure_modifier_1` varchar(255) DEFAULT NULL,
  `procedure_modifier_2` varchar(255) DEFAULT NULL,
  `procedure_modifier_3` varchar(255) DEFAULT NULL,
  `procedure_modifier_4` varchar(255) DEFAULT NULL,
  `reason_code_1` varchar(255) DEFAULT NULL,
  `reason_code_1_description` varchar(255) DEFAULT NULL,
  `reason_code_2` varchar(255) DEFAULT NULL,
  `reason_code_2_description` varchar(255) DEFAULT NULL,
  `rem_member_resp_amount` double DEFAULT NULL,
  `rend_prov_entity_type` varchar(255) DEFAULT NULL,
  `rend_prov_first_name` varchar(255) DEFAULT NULL,
  `rend_prov_last_name_or_org_name` varchar(255) DEFAULT NULL,
  `rend_prov_middle_name` varchar(255) DEFAULT NULL,
  `rend_provider_npi` varchar(255) DEFAULT NULL,
  `rend_prov_taxonomy_code` varchar(255) DEFAULT NULL,
  `revenue_code` varchar(255) DEFAULT NULL,
  `revenue_code_description` varchar(255) DEFAULT NULL,
  `type_of_service` varchar(255) DEFAULT NULL,
  `units` int DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `claim_details`
--

CREATE TABLE `claim_details` (
  `claim_number` varchar(255) NOT NULL,
  `line_number` int NOT NULL,
  `anesthesia_minutes` varchar(255) DEFAULT NULL,
  `billed_amount` double DEFAULT NULL,
  `co_insurance_amount` double DEFAULT NULL,
  `co_insurance_percent` double DEFAULT NULL,
  `co_pay_amount` double DEFAULT NULL,
  `cob_amount` double DEFAULT NULL,
  `covered_amount` double DEFAULT NULL,
  `days` int DEFAULT NULL,
  `deductible_amount` double DEFAULT NULL,
  `denied_amount` double DEFAULT NULL,
  `discount_amount` double DEFAULT NULL,
  `drug_ndc` varchar(255) DEFAULT NULL,
  `drug_quantity` double DEFAULT NULL,
  `drug_unit_of_measure` varchar(255) DEFAULT NULL,
  `notes` longtext,
  `other_adjustment_amount` double DEFAULT NULL,
  `other_adjustment_reason_code` varchar(255) DEFAULT NULL,
  `other_diagnosis_code_1` varchar(255) DEFAULT NULL,
  `other_diagnosis_code_2` varchar(255) DEFAULT NULL,
  `other_diagnosis_code_3` varchar(255) DEFAULT NULL,
  `out_of_pocket_amount` double DEFAULT NULL,
  `payer_paid_amount` double DEFAULT NULL,
  `pharmacy_prescription_number` varchar(255) DEFAULT NULL,
  `place_of_service` varchar(255) DEFAULT NULL,
  `primary_diagnosis_code` varchar(255) DEFAULT NULL,
  `prior_authorization_code` varchar(255) DEFAULT NULL,
  `procedure_code` varchar(255) DEFAULT NULL,
  `procedure_code_description` varchar(255) DEFAULT NULL,
  `procedure_modifier_1` varchar(255) DEFAULT NULL,
  `procedure_modifier_2` varchar(255) DEFAULT NULL,
  `procedure_modifier_3` varchar(255) DEFAULT NULL,
  `procedure_modifier_4` varchar(255) DEFAULT NULL,
  `reason_code_1` varchar(255) DEFAULT NULL,
  `reason_code_1_description` varchar(255) DEFAULT NULL,
  `reason_code_2` varchar(255) DEFAULT NULL,
  `reason_code_2_description` varchar(255) DEFAULT NULL,
  `rem_member_resp_amount` double DEFAULT NULL,
  `rend_prov_entity_type` varchar(255) DEFAULT NULL,
  `rend_prov_first_name` varchar(255) DEFAULT NULL,
  `rend_prov_last_name_or_org_name` varchar(255) DEFAULT NULL,
  `rend_prov_middle_name` varchar(255) DEFAULT NULL,
  `rend_provider_npi` varchar(255) DEFAULT NULL,
  `rend_prov_taxonomy_code` varchar(255) DEFAULT NULL,
  `revenue_code` varchar(255) DEFAULT NULL,
  `revenue_code_description` varchar(255) DEFAULT NULL,
  `service_from_date` date DEFAULT NULL,
  `service_to_date` date DEFAULT NULL,
  `type_of_service` varchar(255) DEFAULT NULL,
  `units` int DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `claim_providers`
--

CREATE TABLE `claim_providers` (
  `claim_number` varchar(255) NOT NULL,
  `provider_type` enum('BILLING','RENDERING') NOT NULL,
  `npi` varchar(255) DEFAULT NULL,
  `first_name` varchar(255) DEFAULT NULL,
  `middle_name` varchar(255) DEFAULT NULL,
  `last_name_or_org_name` varchar(255) DEFAULT NULL,
  `entity_type` varchar(255) DEFAULT NULL,
  `address1` varchar(255) DEFAULT NULL,
  `address2` varchar(255) DEFAULT NULL,
  `city` varchar(255) DEFAULT NULL,
  `provider_postal_code` varchar(255) DEFAULT NULL,
  `state` varchar(255) DEFAULT NULL,
  `country_code` varchar(255) DEFAULT NULL,
  `phone_number` varchar(255) DEFAULT NULL,
  `provider_taxonomy_code` varchar(255) DEFAULT NULL,
  `provider_tin` varchar(255) DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `claim_status_mapping`
--

CREATE TABLE `claim_status_mapping` (
  `status` varchar(255) NOT NULL,
  `description` text,
  `portal_status` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `data_mapping`
--

CREATE TABLE `data_mapping` (
  `type` varchar(255) NOT NULL,
  `value` varchar(255) NOT NULL,
  `description` text,
  `portal_value` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `eligibility`
--

CREATE TABLE `eligibility` (
  `id` int NOT NULL,
  `member_id` char(36) NOT NULL,
  `member_number` varchar(50) NOT NULL,
  `group_number` varchar(50) NOT NULL,
  `plan_id` varchar(255) DEFAULT NULL,
  `insurance_type` varchar(50) DEFAULT NULL,
  `person_number` varchar(50) DEFAULT NULL,
  `plan_coverage_tier` varchar(50) DEFAULT NULL,
  `effective_date` date DEFAULT NULL,
  `termination_date` date DEFAULT NULL,
  `eligibility_begin_date` date DEFAULT NULL,
  `eligibility_end_date` date DEFAULT NULL,
  `medicare_begin_date` date DEFAULT NULL,
  `medicare_end_date` date DEFAULT NULL,
  `location_code` varchar(25) DEFAULT NULL,
  `location_desc` varchar(100) DEFAULT NULL,
  `benefit_status_code` varchar(25) DEFAULT NULL,
  `cobra_qualifying_event_code` varchar(25) DEFAULT NULL,
  `internal_created_ts` datetime(6) DEFAULT NULL,
  `internal_created_by` varchar(100) DEFAULT NULL,
  `internal_updated_ts` datetime(6) DEFAULT NULL,
  `internal_updated_by` varchar(100) DEFAULT NULL,
  `external_created_ts` datetime(6) DEFAULT NULL,
  `external_created_by` varchar(100) DEFAULT NULL,
  `external_updated_ts` datetime(6) DEFAULT NULL,
  `external_updated_by` varchar(100) DEFAULT NULL,
  `created_by_internal` tinyint(1) DEFAULT '0',
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(100) DEFAULT NULL,
  `created_by_system` varchar(100) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(100) DEFAULT NULL,
  `updated_by_system` varchar(100) DEFAULT NULL,
  `terminated_by_job` tinyint(1) DEFAULT '0',
  `terminated_by_job_ts` timestamp NULL DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `employer`
--

CREATE TABLE `employer` (
  `id` int DEFAULT NULL,
  `emp_id` char(36) NOT NULL,
  `group_code` varchar(50) NOT NULL,
  `previous_group_code` varchar(50) DEFAULT NULL,
  `client_code` varchar(50) NOT NULL,
  `client_name` varchar(150) DEFAULT NULL,
  `company_name` varchar(255) DEFAULT NULL,
  `first_name` varchar(100) DEFAULT NULL,
  `last_name` varchar(100) DEFAULT NULL,
  `email` varchar(100) DEFAULT NULL,
  `group_ein` varchar(50) DEFAULT NULL,
  `phone_number` varchar(100) DEFAULT NULL,
  `address1` varchar(255) DEFAULT NULL,
  `address2` varchar(255) DEFAULT NULL,
  `city` varchar(100) DEFAULT NULL,
  `state` varchar(100) DEFAULT NULL,
  `country_code` varchar(100) DEFAULT NULL,
  `postal_code` varchar(100) DEFAULT NULL,
  `client_effective_date` date DEFAULT NULL,
  `renewal_date` varchar(36) DEFAULT NULL,
  `client_termination_date` date DEFAULT NULL,
  `waiting_period` varchar(15) DEFAULT NULL,
  `is_admin_approved` tinyint(1) DEFAULT '0',
  `admin_approved_ts` datetime(6) DEFAULT NULL,
  `is_emp_access_granted` tinyint(1) DEFAULT '0',
  `emp_access_granted_ts` datetime(6) DEFAULT NULL,
  `is_active` tinyint(1) DEFAULT '0',
  `max_termination_allowed_percentage` int DEFAULT NULL,
  `internal_created_ts` datetime(6) DEFAULT NULL,
  `internal_created_by` varchar(100) DEFAULT NULL,
  `internal_updated_ts` datetime(6) DEFAULT NULL,
  `internal_updated_by` varchar(100) DEFAULT NULL,
  `external_created_ts` datetime(6) DEFAULT NULL,
  `external_created_by` varchar(100) DEFAULT NULL,
  `external_updated_ts` datetime(6) DEFAULT NULL,
  `external_updated_by` varchar(100) DEFAULT NULL,
  `created_by_internal` tinyint(1) DEFAULT '0',
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `employer_coverage_details`
--


CREATE TABLE `employer_coverage_details` (
  `id` int NOT NULL,
  `emp_id` varchar(50) DEFAULT NULL,
  `group_number` varchar(50) DEFAULT NULL,
  `policy_start_date` date DEFAULT NULL,
  `policy_end_date` date DEFAULT NULL,
  `policy_duration_months` int DEFAULT NULL,
  `runout_period_months` int DEFAULT NULL,
  `claims_paid_till_date` date DEFAULT NULL,
  `stop_loss_limit` decimal(12,2) DEFAULT NULL COMMENT 'Per Person',
  `aggregate_attachment_point` decimal(14,2) DEFAULT NULL,
  `corridor_percentage` decimal(5,2) DEFAULT NULL,
  `created_at` timestamp NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

--
-- Indexes for dumped tables
--

--
-- Indexes for table `employer_coverage_details`
--
ALTER TABLE `employer_coverage_details`
  ADD PRIMARY KEY (`id`);

--
-- AUTO_INCREMENT for dumped tables
--

--
-- AUTO_INCREMENT for table `employer_coverage_details`
--
ALTER TABLE `employer_coverage_details`
  MODIFY `id` int NOT NULL AUTO_INCREMENT;
COMMIT;


--
-- Table structure for table `employer_locations`
--

CREATE TABLE `employer_locations` (
  `id` int NOT NULL,
  `employer_id` int DEFAULT NULL,
  `emp_id` char(36) NOT NULL,
  `group_code` varchar(50) NOT NULL,
  `location_code` varchar(50) NOT NULL,
  `location_name` varchar(255) DEFAULT NULL,
  `is_active` tinyint(1) DEFAULT '0',
  `is_cobra_location` tinyint(1) DEFAULT '0',
  `internal_created_ts` datetime(6) DEFAULT NULL,
  `internal_created_by` varchar(100) DEFAULT NULL,
  `internal_updated_ts` datetime(6) DEFAULT NULL,
  `internal_updated_by` varchar(100) DEFAULT NULL,
  `external_created_ts` datetime(6) DEFAULT NULL,
  `external_created_by` varchar(100) DEFAULT NULL,
  `external_updated_ts` datetime(6) DEFAULT NULL,
  `external_updated_by` varchar(100) DEFAULT NULL,
  `created_by_internal` tinyint(1) DEFAULT '0',
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `employer_plans`
--

CREATE TABLE `employer_plans` (
  `id` bigint NOT NULL,
  `employer_id` int DEFAULT NULL,
  `emp_id` char(36) NOT NULL,
  `group_code` varchar(50) NOT NULL,
  `location_code` varchar(50) DEFAULT NULL,
  `product` varchar(25) NOT NULL,
  `plan` varchar(25) NOT NULL,
  `group_rank` varchar(25) DEFAULT NULL,
  `coverage_effective_date` date DEFAULT NULL,
  `coverage_termination_date` date DEFAULT NULL,
  `coverage_create_date` date DEFAULT NULL,
  `coverage_change_date` date DEFAULT NULL,
  `plan_description` varchar(50) DEFAULT NULL,
  `is_active` tinyint(1) DEFAULT '0',
  `is_cobra_location` tinyint(1) DEFAULT '0',
  `renewal_id` varchar(50) DEFAULT NULL,
  `internal_created_ts` datetime(6) DEFAULT NULL,
  `internal_created_by` varchar(100) DEFAULT NULL,
  `internal_updated_ts` datetime(6) DEFAULT NULL,
  `internal_updated_by` varchar(100) DEFAULT NULL,
  `external_created_ts` datetime(6) DEFAULT NULL,
  `external_created_by` varchar(100) DEFAULT NULL,
  `external_updated_ts` datetime(6) DEFAULT NULL,
  `external_updated_by` varchar(100) DEFAULT NULL,
  `created_by_internal` tinyint(1) DEFAULT '0',
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(100) DEFAULT NULL,
  `created_by_system` varchar(100) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(100) DEFAULT NULL,
  `updated_by_system` varchar(100) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL,
  `plan_deactivation_reason` varchar(255) DEFAULT NULL,
  `file_id` varchar(255) DEFAULT NULL,
  `plan_deactivation_ts` datetime(6) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `employer_plan_rates`
--

CREATE TABLE `employer_plan_rates` (
  `id` int NOT NULL,
  `emp_id` char(26) NOT NULL,
  `group_number` varchar(50) NOT NULL,
  `plan_id` varchar(10) NOT NULL,
  `coverage_tier` enum('EMP','ESP','ECH','FAM') CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NOT NULL COMMENT 'plan_coverage_tier',
  `stop_loss_carrier` varchar(10) NOT NULL,
  `net_premium` double(10,2) NOT NULL DEFAULT '0.00' COMMENT '"Net Premium \r\n(Final Sold Rate Minus  Commission(s))"',
  `stop_loss_agg_premium` double(10,2) NOT NULL DEFAULT '0.00',
  `stop_loss_spec_premium` double(10,2) NOT NULL DEFAULT '0.00',
  `claims_funding` double(10,2) NOT NULL DEFAULT '0.00',
  `agg_accomodation` double(10,2) NOT NULL DEFAULT '0.00',
  `final_sold_rate` double(10,2) NOT NULL,
  `effective_from` date NOT NULL,
  `effective_to` date DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `formulary_details`
--

CREATE TABLE `formulary_details` (
  `id` bigint NOT NULL,
  `adv3t_excluded` varchar(255) DEFAULT NULL,
  `adv3t_tier` varchar(255) DEFAULT NULL,
  `adv_um` varchar(255) DEFAULT NULL,
  `brand_generic` varchar(255) DEFAULT NULL,
  `cigna_ppaca` varchar(255) DEFAULT NULL,
  `cigna_service_date` varchar(255) DEFAULT NULL,
  `cigna_speciality` varchar(255) DEFAULT NULL,
  `drug_cls_desc` varchar(255) DEFAULT NULL,
  `fdb_brand_name` varchar(255) DEFAULT NULL,
  `fdb_gcn` varchar(255) DEFAULT NULL,
  `fdb_generic_name` varchar(255) DEFAULT NULL,
  `fdb_gtc_desc` varchar(255) DEFAULT NULL,
  `fdb_label_name` varchar(255) DEFAULT NULL,
  `fdb_stc_desc` varchar(255) DEFAULT NULL,
  `fdb_ndc` varchar(255) DEFAULT NULL,
  `hicl_name` varchar(255) DEFAULT NULL,
  `trade_name` varchar(255) DEFAULT NULL,
  `type` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `members`
--

CREATE TABLE `members` (
  `member_id` char(36) NOT NULL,
  `ssn` varchar(50) DEFAULT NULL,
  `relationship` varchar(50) DEFAULT NULL,
  `date_of_birth` varchar(50) DEFAULT NULL,
  `age` int DEFAULT NULL,
  `first_name` varchar(255) DEFAULT NULL,
  `middle_name` varchar(150) DEFAULT NULL,
  `last_name` varchar(255) DEFAULT NULL,
  `gender` varchar(25) DEFAULT NULL,
  `subscriber_ssn` varchar(25) DEFAULT NULL,
  `member_number` varchar(25) DEFAULT NULL,
  `person_number` varchar(15) DEFAULT NULL,
  `group_number` varchar(25) DEFAULT NULL,
  `employee_code` varchar(50) DEFAULT NULL,
  `subscriber_indicator` varchar(25) DEFAULT NULL,
  `employment_status_code` varchar(25) DEFAULT NULL,
  `student_status_code` varchar(25) DEFAULT NULL,
  `marital_status_code` varchar(25) DEFAULT NULL,
  `location_code` varchar(25) DEFAULT NULL,
  `hiring_date` varchar(25) DEFAULT NULL,
  `job_termination_date` varchar(25) DEFAULT NULL,
  `qle_enrollment_date` date DEFAULT NULL,
  `qle_enrollment_reason` varchar(255) DEFAULT NULL,
  `qle_enrollment_done_date` datetime(6) DEFAULT NULL,
  `qle_termination_date` date DEFAULT NULL,
  `qle_termination_reason` varchar(255) DEFAULT NULL,
  `qle_termination_done_date` datetime(6) DEFAULT NULL,
  `last_date_of_previous_coverage` date DEFAULT NULL,
  `employment_status_date` date DEFAULT NULL,
  `benefit_status_code` varchar(25) DEFAULT NULL,
  `cobra_qualifying_event_code` varchar(25) DEFAULT NULL,
  `email` varchar(255) DEFAULT NULL,
  `cell_phone` varchar(100) DEFAULT NULL,
  `home_phone` varchar(100) DEFAULT NULL,
  `work_phone` varchar(100) DEFAULT NULL,
  `address1` varchar(255) DEFAULT NULL,
  `address2` varchar(255) DEFAULT NULL,
  `city` varchar(255) DEFAULT NULL,
  `state` varchar(255) DEFAULT NULL,
  `country_code` varchar(100) DEFAULT NULL,
  `postal_code` varchar(50) DEFAULT NULL,
  `internal_created_ts` datetime(6) DEFAULT NULL,
  `internal_created_by` varchar(100) DEFAULT NULL,
  `internal_updated_ts` datetime(6) DEFAULT NULL,
  `internal_updated_by` varchar(100) DEFAULT NULL,
  `external_created_ts` datetime(6) DEFAULT NULL,
  `external_created_by` varchar(100) DEFAULT NULL,
  `external_updated_ts` datetime(6) DEFAULT NULL,
  `external_updated_by` varchar(100) DEFAULT NULL,
  `created_by_internal` tinyint(1) DEFAULT '0',
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(100) DEFAULT NULL,
  `created_by_system` varchar(100) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(100) DEFAULT NULL,
  `updated_by_system` varchar(100) DEFAULT NULL,
  `tpa_id` varchar(50) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `plans`
--

CREATE TABLE `plans` (
  `plan_id` varchar(255) NOT NULL,
  `alt_plan_id` varchar(255) DEFAULT NULL,
  `mapped_plan_id` varchar(255) DEFAULT NULL,
  `name` varchar(255) DEFAULT NULL,
  `display_plan_name` varchar(255) DEFAULT NULL,
  `carrier` varchar(255) DEFAULT NULL,
  `network_id` int DEFAULT NULL,
  `plan_type` enum('DENTAL','MEDICAL','VISION') DEFAULT NULL,
  `display_plan_type` varchar(255) DEFAULT NULL,
  `doc_url` varchar(255) DEFAULT NULL,
  `type` varchar(255) DEFAULT NULL,
  `site_suffix` varchar(255) DEFAULT NULL,
  `formulary` varchar(255) DEFAULT NULL,
  `member_portal_verbiage` varchar(255) DEFAULT NULL,
  `spd_url` varchar(255) DEFAULT NULL,
  `sbc_url` varchar(255) DEFAULT NULL,
  `sob_url` varchar(255) DEFAULT NULL,
  `rx_tier1` varchar(255) DEFAULT NULL,
  `rx_tier2` varchar(255) DEFAULT NULL,
  `rx_tier3` varchar(255) DEFAULT NULL,
  `start_date` varchar(255) DEFAULT NULL,
  `end_date` varchar(255) DEFAULT NULL,
  `status` enum('ACTIVE','INACTIVE') DEFAULT NULL,
  `tpa_id` varchar(255) DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `network` varchar(255) DEFAULT NULL,
  `medical_network_verbiage` varchar(255) DEFAULT NULL,
  `sequence_no` int NOT NULL DEFAULT '0',
  `plan_category` varchar(255) DEFAULT NULL,
  `plan_sub_category` varchar(255) DEFAULT NULL,
  `gap_individual_deductible` varchar(255) DEFAULT NULL,
  `gap_family_deductible` varchar(255) DEFAULT NULL,
  `gap_individual_combined_max_benefit` varchar(255) DEFAULT NULL,
  `gap_family_combined_max_benefit` varchar(255) DEFAULT NULL,
  `gap_individual_inpatient_max_benefit` varchar(255) DEFAULT NULL,
  `gap_family_inpatient_max_benefit` varchar(255) DEFAULT NULL,
  `gap_individual_outpatient_max_benefit` varchar(255) DEFAULT NULL,
  `gap_family_outpatient_max_benefit` varchar(255) DEFAULT NULL,
  `gap_coinsurance` varchar(255) DEFAULT NULL,
  `office_visit_benefit_dollar_amount` varchar(255) DEFAULT NULL,
  `office_visit_limit` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `provider_info`
--

CREATE TABLE `provider_info` (
  `provider_id` varchar(50) NOT NULL,
  `rating` varchar(25) NOT NULL,
  `charges` varchar(25) NOT NULL,
  `created_by` varchar(100) DEFAULT NULL,
  `created_ts` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'Creation Timestamp',
  `updated_by` varchar(100) DEFAULT NULL,
  `updated_ts` timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT 'Last Update Timestamp'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `rx_benefits`
--

CREATE TABLE `rx_benefits` (
  `id` bigint NOT NULL,
  `co_pay` double DEFAULT NULL,
  `formulary_tier` varchar(255) DEFAULT NULL,
  `product_label` varchar(255) DEFAULT NULL,
  `therapeutic_class` varchar(255) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `Stop_Loss_Report`
--

CREATE TABLE `Stop_Loss_Report` (
  `group_id` int DEFAULT '1',
  `policy_month` date DEFAULT NULL,
  `member_only` int DEFAULT NULL,
  `member_spouse` int DEFAULT NULL,
  `member_children` int DEFAULT NULL,
  `family` int DEFAULT NULL,
  `primary_member_lives` int DEFAULT NULL,
  `monthly_attachment` decimal(12,2) DEFAULT NULL,
  `liability_limit_ytd` decimal(12,2) DEFAULT NULL,
  `medical_claims` decimal(12,2) DEFAULT NULL,
  `prescription_claims` decimal(12,2) DEFAULT NULL,
  `ineligible_claims` decimal(12,2) DEFAULT NULL,
  `specific_reimbursements` decimal(12,2) DEFAULT NULL,
  `eligible_paid_claims_mtd` decimal(12,2) DEFAULT NULL,
  `eligible_paid_claims_ytd` decimal(12,2) DEFAULT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- --------------------------------------------------------

--
-- Table structure for table `tpas`
--

CREATE TABLE `tpas` (
  `tpa_id` varchar(36) NOT NULL,
  `company_name` varchar(255) DEFAULT NULL,
  `first_name` varchar(255) DEFAULT NULL,
  `middle_name` varchar(255) DEFAULT NULL,
  `last_name` varchar(255) DEFAULT NULL,
  `email` varchar(255) DEFAULT NULL,
  `tpa_custom_id` varchar(255) DEFAULT NULL,
  `status` enum('ACTIVE','INACTIVE') DEFAULT NULL,
  `created_ts` datetime(6) DEFAULT NULL,
  `created_by` varchar(255) DEFAULT NULL,
  `created_by_system` varchar(255) DEFAULT NULL,
  `updated_ts` datetime(6) DEFAULT NULL,
  `updated_by` varchar(255) DEFAULT NULL,
  `updated_by_system` varchar(255) DEFAULT NULL,
  `is_migrated_account` tinyint(1) DEFAULT '0'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

--
-- Indexes for dumped tables
--

--
-- Indexes for table `account`
--
ALTER TABLE `account`
  ADD PRIMARY KEY (`account_id`);

--
-- Indexes for table `accumulator`
--
ALTER TABLE `accumulator`
  ADD PRIMARY KEY (`id`);

--
-- Indexes for table `agency_details`
--
ALTER TABLE `agency_details`
  ADD PRIMARY KEY (`agency_id`),
  ADD UNIQUE KEY `identification_number` (`identification_number`);

--
-- Indexes for table `broker_details`
--
ALTER TABLE `broker_details`
  ADD PRIMARY KEY (`broker_id`);

--
-- Indexes for table `broker_employer_mapping`
--
ALTER TABLE `broker_employer_mapping`
  ADD PRIMARY KEY (`broker_id`,`group_number`);

--
-- Indexes for table `claim`
--
ALTER TABLE `claim`
  ADD PRIMARY KEY (`claim_number`);

--
-- Indexes for table `claim_details`
--
ALTER TABLE `claim_details`
  ADD PRIMARY KEY (`claim_number`,`line_number`);

--
-- Indexes for table `claim_providers`
--
ALTER TABLE `claim_providers`
  ADD PRIMARY KEY (`claim_number`,`provider_type`);

--
-- Indexes for table `claim_status_mapping`
--
ALTER TABLE `claim_status_mapping`
  ADD PRIMARY KEY (`status`);

--
-- Indexes for table `data_mapping`
--
ALTER TABLE `data_mapping`
  ADD PRIMARY KEY (`type`,`value`);

--
-- Indexes for table `eligibility`
--
ALTER TABLE `eligibility`
  ADD PRIMARY KEY (`id`),
  ADD KEY `FK4tqod9rqbeuel0rmis7f2lh5x` (`member_id`),
  ADD KEY `idx_eligibility_groupnumber_effective_termination` (`group_number`,`effective_date`,`termination_date`),
  ADD KEY `idx_eligibility_member` (`member_id`),
  ADD KEY `idx_eligibility_member_insurance` (`member_id`,`insurance_type`),
  ADD KEY `idx_eligibility_lookup` (`member_id`);

--
-- Indexes for table `employer`
--
ALTER TABLE `employer`
  ADD PRIMARY KEY (`emp_id`),
  ADD KEY `idx_employer_clientname_groupcode` (`client_name`,`group_code`),
  ADD KEY `idx_employer_isadminapproved` (`is_admin_approved`),
  ADD KEY `idx_employer_adminapprovedts` (`admin_approved_ts` DESC),
  ADD KEY `idx_employer_group_code` (`group_code`),
  ADD KEY `idx_employer_client_name` (`client_name`),
  ADD KEY `idx_employer_join_search` (`group_code`,`client_name`),
  ADD KEY `idx_employer_filters` (`is_admin_approved`,`is_emp_access_granted`,`tpa_id`);

--
-- Indexes for table `employer_locations`
--
ALTER TABLE `employer_locations`
  ADD PRIMARY KEY (`id`);

--
-- Indexes for table `employer_plans`
--
ALTER TABLE `employer_plans`
  ADD PRIMARY KEY (`id`),
  ADD KEY `idx_employerplans_empid_product_isactive` (`emp_id`,`product`,`is_active`),
  ADD KEY `idx_employerplans_empid_plan_isactive` (`emp_id`,`plan`,`is_active`),
  ADD KEY `idx_plans_composite` (`emp_id`,`is_active`,`plan`,`product`,`is_cobra_location`),
  ADD KEY `idx_employer_plans_filter` (`emp_id`,`is_active`,`product`,`plan`,`is_cobra_location`);

--
-- Indexes for table `employer_plan_rates`
--
ALTER TABLE `employer_plan_rates`
  ADD PRIMARY KEY (`id`),
  ADD KEY `group_number` (`group_number`),
  ADD KEY `plan_id` (`plan_id`),
  ADD KEY `coverage_tier` (`coverage_tier`),
  ADD KEY `emp_id` (`emp_id`);

--
-- Indexes for table `formulary_details`
--
ALTER TABLE `formulary_details`
  ADD PRIMARY KEY (`id`),
  ADD KEY `fdb_gcn` (`fdb_gcn`);

--
-- Indexes for table `members`
--
ALTER TABLE `members`
  ADD PRIMARY KEY (`member_id`),
  ADD KEY `idx_members_group_member` (`group_number`,`member_id`),
  ADD KEY `idx_members_membernumber_personnumber` (`member_number`,`person_number`),
  ADD KEY `idx_members_firstname_dob` (`first_name`,`date_of_birth`),
  ADD KEY `idx_members_group_lookup` (`group_number`,`member_id`),
  ADD KEY `idx_members_sort` (`member_number`),
  ADD KEY `idx_members_number` (`member_number`);

--
-- Indexes for table `plans`
--
ALTER TABLE `plans`
  ADD PRIMARY KEY (`plan_id`);

--
-- Indexes for table `provider_info`
--
ALTER TABLE `provider_info`
  ADD PRIMARY KEY (`provider_id`);

--
-- Indexes for table `rx_benefits`
--
ALTER TABLE `rx_benefits`
  ADD PRIMARY KEY (`id`);

--
-- Indexes for table `tpas`
--
ALTER TABLE `tpas`
  ADD PRIMARY KEY (`tpa_id`),
  ADD UNIQUE KEY `email` (`email`);

--
-- AUTO_INCREMENT for dumped tables
--

--
-- AUTO_INCREMENT for table `accumulator`
--
ALTER TABLE `accumulator`
  MODIFY `id` int NOT NULL AUTO_INCREMENT;

--
-- AUTO_INCREMENT for table `eligibility`
--
ALTER TABLE `eligibility`
  MODIFY `id` int NOT NULL AUTO_INCREMENT;

--
-- AUTO_INCREMENT for table `employer_locations`
--
ALTER TABLE `employer_locations`
  MODIFY `id` int NOT NULL AUTO_INCREMENT;

--
-- AUTO_INCREMENT for table `employer_plans`
--
ALTER TABLE `employer_plans`
  MODIFY `id` bigint NOT NULL AUTO_INCREMENT;

--
-- AUTO_INCREMENT for table `employer_plan_rates`
--
ALTER TABLE `employer_plan_rates`
  MODIFY `id` int NOT NULL AUTO_INCREMENT;

--
-- AUTO_INCREMENT for table `formulary_details`
--
ALTER TABLE `formulary_details`
  MODIFY `id` bigint NOT NULL AUTO_INCREMENT;

--
-- AUTO_INCREMENT for table `rx_benefits`
--
ALTER TABLE `rx_benefits`
  MODIFY `id` bigint NOT NULL AUTO_INCREMENT;
COMMIT;
