-- Simplify business units: merge product-level BUs into BUSINESS/MARKETING

UPDATE categorization_rules SET business_unit = 'BUSINESS'
WHERE business_unit IN ('DEV_INFRA', 'INNERHAVEN', 'NUPALZ', 'SHIPKIT', 'BRAVURA');

UPDATE categorization_rules SET business_unit = 'MARKETING'
WHERE business_unit = 'POSTPILOT';

UPDATE categorization_rules SET business_unit = 'PERSONAL'
WHERE business_unit = 'TRADING';

UPDATE accounts SET default_business_unit = 'BUSINESS'
WHERE default_business_unit IN ('DEV_INFRA', 'INNERHAVEN', 'NUPALZ', 'POSTPILOT', 'SHIPKIT', 'BRAVURA');

UPDATE accounts SET default_business_unit = 'PERSONAL'
WHERE default_business_unit = 'TRADING';

UPDATE transactions SET business_unit = 'BUSINESS'
WHERE business_unit IN ('DEV_INFRA', 'INNERHAVEN', 'NUPALZ', 'SHIPKIT', 'BRAVURA');

UPDATE transactions SET business_unit = 'MARKETING'
WHERE business_unit = 'POSTPILOT';

UPDATE transactions SET business_unit = 'PERSONAL'
WHERE business_unit = 'TRADING';
