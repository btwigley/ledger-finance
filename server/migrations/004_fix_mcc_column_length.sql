-- Fix mcc column: Plaid merchant_entity_id is ~37 chars, not a 4-digit MCC code
ALTER TABLE transactions MODIFY COLUMN mcc VARCHAR(64);
