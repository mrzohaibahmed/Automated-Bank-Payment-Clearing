-- =====================================================================
-- SQLite seed data. Amounts are integer paisa (75000000 = 750,000.00 PKR).
-- Seed data: 50 REMITTED collections across 6 banks x CD/PLS,
-- plus 2 decoys (1 REVERSED, 1 CLEARED) that the matcher must never count.
-- All names and account numbers are fictional.
--
-- Company bank accounts:
--   ABL    CD 1001001001   PLS 1001001002
--   UBL    CD 2002002001   PLS 2002002002
--   HBL    CD 3003003001   PLS 3003003002
--   JS     CD 4004004001   PLS 4004004002
--   MEEZAN CD 5005005001   PLS 5005005002
--   BOK    CD 6006006001   PLS 6006006002
--
-- TRICKY CASES (tag in [] on each row):
--   [T1] COL-10016/10017  same amount + account + date, both cheques, no bank_ref
--                         -> only the cheque number tells them apart
--   [T2] COL-10037/10038  same amount + account + date, both CASH, no bank_ref
--                         -> cannot be told apart: must ALWAYS go to review
--   [T3] COL-10025/10026  same amount + account + date, CASH, different bank_ref
--   [T4] COL-10005/10006  same amount + account + date, CASH, one with bank_ref, one without
--   [T5] COL-10011/10012  same amount + bank + date, but CD vs PLS
--   [T6] COL-10021/10022  same amount + account, different dates
--   [T7] COL-10030/10031  amounts differ by 0.01 (no tolerance allowed)
--   [T8] COL-10001/10028  same cheque number, different drawee banks
--   [T9] COL-10046/10047  same amount + account + date: one CHEQUE, one CASH
--   [T10] COL-10004, 10024, 10048  post-dated cheques (maturity after receipt)
--   [T11] COL-10007  cheque number with leading zeros
--   [T12] COL-10051 (REVERSED) has the same amount/account/date as T1;
--         COL-10052 (CLEARED) has the same amount/account as COL-10008
--   Many records have bank_ref = NULL.
-- =====================================================================

-- --------------------------- ABL ------------------------------------
-- [T8]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10001', 'Al-Madina Cement Traders', 'CUST-30001', 75000000, 'CHEQUE', '2026-12-08', '2026-12-08', 'MCB', '10045871', 'ABL-DS-55101', 'ABL', '1001001001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10002', 'Khyber Building Material', 'CUST-30002', 125000000, 'CASH', '2026-12-08', NULL, NULL, NULL, 'ABL-DS-55102', 'ABL', '1001001001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10003', 'Punjab Construction Supplies', 'CUST-30003', 48050050, 'CHEQUE', '2026-12-09', '2026-12-09', 'NBP', '20011452', NULL, 'ABL', '1001001001', 'CD');
-- [T10]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10004', 'Indus Builders Depot', 'CUST-30004', 200000000, 'CHEQUE', '2026-12-10', '2026-12-20', 'HBL', '30077810', 'ABL-DS-55140', 'ABL', '1001001001', 'CD');
-- [T4]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10005', 'Margalla Traders', 'CUST-30005', 30000000, 'CASH', '2026-12-09', NULL, NULL, NULL, 'ABL-DS-55120', 'ABL', '1001001002', 'PLS');
-- [T4]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10006', 'Sarhad Cement Agency', 'CUST-30006', 30000000, 'CASH', '2026-12-09', NULL, NULL, NULL, NULL, 'ABL', '1001001002', 'PLS');
-- [T11]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10007', 'Al-Madina Cement Traders', 'CUST-30001', 12500000, 'CHEQUE', '2026-12-11', '2026-12-11', 'UBL', '00012345', NULL, 'ABL', '1001001002', 'PLS');

-- --------------------------- UBL ------------------------------------
-- [T12]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10008', 'Ravi Hardware & Cement', 'CUST-30007', 90000000, 'CHEQUE', '2026-12-08', '2026-12-08', 'MCB', '10045872', 'UBL-TR-7781', 'UBL', '2002002001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10009', 'Swat Valley Builders', 'CUST-30008', 45000000, 'CASH', '2026-12-10', NULL, NULL, NULL, 'UBL-TR-7790', 'UBL', '2002002001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10010', 'Peshawar Cement House', 'CUST-30009', 157525075, 'CHEQUE', '2026-12-10', '2026-12-10', 'ALFALAH', '55500123', NULL, 'UBL', '2002002001', 'CD');
-- [T5]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10011', 'Khyber Building Material', 'CUST-30002', 60000000, 'CHEQUE', '2026-12-12', '2026-12-12', 'HBL', '30077811', 'UBL-TR-7802', 'UBL', '2002002001', 'CD');
-- [T5]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10012', 'Gandhara Traders', 'CUST-30010', 60000000, 'CHEQUE', '2026-12-12', '2026-12-12', 'MCB', '10045873', NULL, 'UBL', '2002002002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10013', 'Mardan Building Store', 'CUST-30011', 8500000, 'CASH', '2026-12-11', NULL, NULL, NULL, 'UBL-TR-7799', 'UBL', '2002002002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10014', 'Kohat Construction Co', 'CUST-30012', 250000000, 'CHEQUE', '2026-12-09', '2026-12-09', 'NBP', '20011460', 'UBL-TR-7785', 'UBL', '2002002002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10015', 'Punjab Construction Supplies', 'CUST-30003', 9999999, 'CASH', '2026-12-13', NULL, NULL, NULL, NULL, 'UBL', '2002002002', 'PLS');

-- --------------------------- HBL ------------------------------------
-- [T1]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10016', 'Indus Builders Depot', 'CUST-30004', 50000000, 'CHEQUE', '2026-12-10', '2026-12-10', 'MCB', '10045880', NULL, 'HBL', '3003003001', 'CD');
-- [T1]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10017', 'Margalla Traders', 'CUST-30005', 50000000, 'CHEQUE', '2026-12-10', '2026-12-10', 'UBL', '00012399', NULL, 'HBL', '3003003001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10018', 'Sarhad Cement Agency', 'CUST-30006', 110000000, 'CASH', '2026-12-09', NULL, NULL, NULL, 'HBL-CR-901', 'HBL', '3003003001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10019', 'Ravi Hardware & Cement', 'CUST-30007', 35000000, 'CHEQUE', '2026-12-11', '2026-12-11', 'MEEZAN', '77012001', 'HBL-CR-915', 'HBL', '3003003001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10020', 'Swat Valley Builders', 'CUST-30008', 500000, 'CASH', '2026-12-12', NULL, NULL, NULL, NULL, 'HBL', '3003003001', 'CD');
-- [T6]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10021', 'Peshawar Cement House', 'CUST-30009', 82000000, 'CHEQUE', '2026-12-08', '2026-12-08', 'BOK', '66010021', 'HBL-CR-880', 'HBL', '3003003002', 'PLS');
-- [T6]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10022', 'Gandhara Traders', 'CUST-30010', 82000000, 'CHEQUE', '2026-12-09', '2026-12-09', 'BOK', '66010022', NULL, 'HBL', '3003003002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10023', 'Mardan Building Store', 'CUST-30011', 145000000, 'CASH', '2026-12-10', NULL, NULL, NULL, 'HBL-CR-905', 'HBL', '3003003002', 'PLS');
-- [T10]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10024', 'Kohat Construction Co', 'CUST-30012', 27500000, 'CHEQUE', '2026-12-13', '2026-12-18', 'ALFALAH', '55500150', NULL, 'HBL', '3003003002', 'PLS');

-- --------------------------- JS -------------------------------------
-- [T3]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10025', 'Al-Madina Cement Traders', 'CUST-30001', 65000000, 'CASH', '2026-12-08', NULL, NULL, NULL, 'JS-DEP-3101', 'JS', '4004004001', 'CD');
-- [T3]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10026', 'Khyber Building Material', 'CUST-30002', 65000000, 'CASH', '2026-12-08', NULL, NULL, NULL, 'JS-DEP-3102', 'JS', '4004004001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10027', 'Punjab Construction Supplies', 'CUST-30003', 180000000, 'CHEQUE', '2026-12-10', '2026-12-10', 'HBL', '30077825', NULL, 'JS', '4004004001', 'CD');
-- [T8]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10028', 'Indus Builders Depot', 'CUST-30004', 22000000, 'CHEQUE', '2026-12-11', '2026-12-11', 'NBP', '10045871', 'JS-DEP-3120', 'JS', '4004004001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10029', 'Margalla Traders', 'CUST-30005', 325000000, 'CHEQUE', '2026-12-09', '2026-12-09', 'UBL', '00012400', 'JS-DEP-3108', 'JS', '4004004002', 'PLS');
-- [T7]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10030', 'Sarhad Cement Agency', 'CUST-30006', 41000000, 'CASH', '2026-12-12', NULL, NULL, NULL, NULL, 'JS', '4004004002', 'PLS');
-- [T7]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10031', 'Ravi Hardware & Cement', 'CUST-30007', 41000001, 'CASH', '2026-12-12', NULL, NULL, NULL, NULL, 'JS', '4004004002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10032', 'Swat Valley Builders', 'CUST-30008', 76000000, 'CHEQUE', '2026-12-13', '2026-12-13', 'NBP', '20011490', NULL, 'JS', '4004004002', 'PLS');

-- --------------------------- MEEZAN ---------------------------------
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10033', 'Peshawar Cement House', 'CUST-30009', 95000000, 'CHEQUE', '2026-12-08', '2026-12-08', 'ALFALAH', '55500131', 'MZN-551200', 'MEEZAN', '5005005001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10034', 'Gandhara Traders', 'CUST-30010', 120000000, 'CASH', '2026-12-09', NULL, NULL, NULL, 'MZN-551210', 'MEEZAN', '5005005001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10035', 'Mardan Building Store', 'CUST-30011', 33333333, 'CHEQUE', '2026-12-10', '2026-12-10', 'HBL', '30077840', NULL, 'MEEZAN', '5005005001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10036', 'Kohat Construction Co', 'CUST-30012', 70000000, 'CHEQUE', '2026-12-12', '2026-12-12', 'MEEZAN', '77012050', 'MZN-551260', 'MEEZAN', '5005005001', 'CD');
-- [T2]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10037', 'Al-Madina Cement Traders', 'CUST-30001', 25000000, 'CASH', '2026-12-11', NULL, NULL, NULL, NULL, 'MEEZAN', '5005005002', 'PLS');
-- [T2]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10038', 'Khyber Building Material', 'CUST-30002', 25000000, 'CASH', '2026-12-11', NULL, NULL, NULL, NULL, 'MEEZAN', '5005005002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10039', 'Punjab Construction Supplies', 'CUST-30003', 165000000, 'CHEQUE', '2026-12-09', '2026-12-09', 'MCB', '10045895', 'MZN-551215', 'MEEZAN', '5005005002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10040', 'Indus Builders Depot', 'CUST-30004', 999999999, 'CHEQUE', '2026-12-13', '2026-12-13', 'NBP', '20011500', NULL, 'MEEZAN', '5005005002', 'PLS');

-- --------------------------- BOK ------------------------------------
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10041', 'Margalla Traders', 'CUST-30005', 54000000, 'CASH', '2026-12-08', NULL, NULL, NULL, 'BOK-PSH-4410', 'BOK', '6006006001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10042', 'Sarhad Cement Agency', 'CUST-30006', 88000000, 'CHEQUE', '2026-12-09', '2026-12-09', 'BOK', '66010030', NULL, 'BOK', '6006006001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10043', 'Ravi Hardware & Cement', 'CUST-30007', 12500000, 'CHEQUE', '2026-12-10', '2026-12-10', 'HBL', '30077850', 'BOK-PSH-4425', 'BOK', '6006006001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10044', 'Swat Valley Builders', 'CUST-30008', 199999950, 'CASH', '2026-12-11', NULL, NULL, NULL, NULL, 'BOK', '6006006001', 'CD');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10045', 'Peshawar Cement House', 'CUST-30009', 30000000, 'CHEQUE', '2026-12-12', '2026-12-12', 'UBL', '00012410', NULL, 'BOK', '6006006001', 'CD');
-- [T9]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10046', 'Gandhara Traders', 'CUST-30010', 61500000, 'CHEQUE', '2026-12-08', '2026-12-08', 'MEEZAN', '77012060', 'BOK-PSH-4405', 'BOK', '6006006002', 'PLS');
-- [T9]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10047', 'Mardan Building Store', 'CUST-30011', 61500000, 'CASH', '2026-12-08', NULL, NULL, NULL, NULL, 'BOK', '6006006002', 'PLS');
-- [T10]
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10048', 'Kohat Construction Co', 'CUST-30012', 132500000, 'CHEQUE', '2026-12-10', '2026-12-22', 'ALFALAH', '55500170', NULL, 'BOK', '6006006002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10049', 'Al-Madina Cement Traders', 'CUST-30001', 4500000, 'CASH', '2026-12-13', NULL, NULL, NULL, 'BOK-PSH-4460', 'BOK', '6006006002', 'PLS');
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type)
VALUES ('COL-10050', 'Khyber Building Material', 'CUST-30002', 100000000, 'CHEQUE', '2026-12-14', '2026-12-14', 'MCB', '10045899', NULL, 'BOK', '6006006002', 'PLS');

-- --------------------------- DECOYS [T12] ----------------------------
-- A bounced cheque, already REVERSED. Same amount/account/date as the T1 pair.
INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type, status, reversed_at, reversed_by, reversal_ref)
VALUES ('COL-10051', 'Punjab Construction Supplies', 'CUST-30003', 50000000, 'CHEQUE', '2026-12-10', '2026-12-10', 'MCB', '10045881', NULL, 'HBL', '3003003001', 'CD', 'REVERSED', '2026-12-11T05:00:00.000+00:00', 'finance.manual', 'EBS-REV-2026-0412');

-- A record cleared earlier, with the bank txn that cleared it.
-- Same amount and account as COL-10008.
INSERT INTO bank_txns (txn_id, bank, account_no, account_type, amount_paisa, currency, txn_type, cheque_no, drawee_bank, value_date, txn_time, narration, raw_payload, match_status, match_reason, received_at)
VALUES ('UBL-HIST-0001', 'UBL', '2002002001', 'CD', 90000000, 'PKR', 'CREDIT', '10045870', 'MCB', '2026-12-05', '2026-12-05T11:20:00+05:00', 'CLG CHQ 10045870 MCB INDUS BUILDERS', '{"seed":true,"txnId":"UBL-HIST-0001","amount":"900000.00"}', 'CLEARED', 'Seed: historical clearing', '2026-12-05T06:20:00.000+00:00');

INSERT INTO collections (col_no, customer, oracle_account, amount_paisa, payment_mode, receipt_date, maturity_date, customer_bank, cheque_no, bank_ref, remit_bank, remit_account, account_type, status, cleared_at, cleared_by, matched_bank, matched_txn_id)
VALUES ('COL-10052', 'Indus Builders Depot', 'CUST-30004', 90000000, 'CHEQUE', '2026-12-03', '2026-12-03', 'MCB', '10045870', 'UBL-TR-7750', 'UBL', '2002002001', 'CD', 'CLEARED', '2026-12-05T11:25:00+05:00', 'finance.manual', 'UBL', 'UBL-HIST-0001');

INSERT INTO audit_log (actor, action, bank, txn_id, col_no, decision, reason, raw_message)
VALUES ('seed', 'SEED', 'UBL', 'UBL-HIST-0001', 'COL-10052', 'CLEARED', 'Historical record loaded by the seed script', '{"seed":true,"txnId":"UBL-HIST-0001","amount":"900000.00"}');
