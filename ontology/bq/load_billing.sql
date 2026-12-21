-- 스테이지(_stage_billing) → billing_cost. 같은 고객·청구월은 지우고 다시 넣는다(재실행 안전).
-- 파라미터: @customer, @source_file
DELETE FROM cost_ontology_raw.billing_cost
WHERE customer = @customer
  AND invoice_month IN (SELECT DISTINCT PARSE_DATE('%Y%m', INVOICE_MONTH) FROM cost_ontology_raw._stage_billing);

INSERT INTO cost_ontology_raw.billing_cost
SELECT @customer, PARSE_DATE('%Y%m', INVOICE_MONTH), USAGE_DATE, PROJECT_ID, PROJECT_NAME, SERVICE_ID, SERVICE_NAME,
       SKU_ID, SKU_NAME, USAGE_UNIT, CAST(USAGE AS BIGNUMERIC), CAST(FINAL_COST AS BIGNUMERIC), @source_file,
       CURRENT_TIMESTAMP()
FROM cost_ontology_raw._stage_billing;

DROP TABLE cost_ontology_raw._stage_billing;
