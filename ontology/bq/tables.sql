-- 비용 온톨로지 BQ 객체. 실행: ontology\README.md 1절
-- 원천(raw): CSV 그대로 + 고객·적재 정보. 정제(cost_ontology): 에이전트가 보는 뷰.

CREATE SCHEMA IF NOT EXISTS cost_ontology_raw
OPTIONS (location = 'asia-northeast3', description = '청구 CSV 원천 적재. 에이전트는 직접 보지 않는다.');

CREATE SCHEMA IF NOT EXISTS cost_ontology
OPTIONS (location = 'asia-northeast3', description = '비용 온톨로지 정제 뷰. 데이터 에이전트·KC가 보는 데이터셋.');

CREATE TABLE IF NOT EXISTS cost_ontology_raw.billing_cost (
  customer      STRING     OPTIONS (description = '고객 키. 청구 CSV 파일 이름의 고객 부분'),
  invoice_month DATE       OPTIONS (description = '청구월(해당 월 1일). CSV INVOICE_MONTH(YYYYMM)'),
  usage_date    DATE       OPTIONS (description = '사용일. 청구월보다 앞 날짜가 있을 수 있음'),
  project_id    STRING,
  project_name  STRING,
  service_id    STRING,
  service_name  STRING,
  sku_id        STRING,
  sku_name      STRING,
  usage_unit    STRING,
  usage         BIGNUMERIC,
  cost          BIGNUMERIC OPTIONS (description = 'CSV FINAL_COST. 음수는 크레딧·조정'),
  source_file   STRING     OPTIONS (description = '적재한 CSV 파일 이름'),
  loaded_at     TIMESTAMP
)
PARTITION BY invoice_month
CLUSTER BY customer, service_name
OPTIONS (description = '청구 CSV 원천 행. 적재: ontology/load_billing.ps1');

CREATE OR REPLACE VIEW cost_ontology.daily_cost (
  customer      OPTIONS (description = '고객 키(고객사 이름). 예: 고객 목록은 SELECT DISTINCT customer'),
  invoice_month OPTIONS (description = '청구월(해당 월 1일 DATE). 월 비용은 항상 이 열 기준으로 합산'),
  usage_date    OPTIONS (description = '사용일. 일별 추이에만 사용. 청구월보다 앞 날짜가 섞여 있음'),
  project_id    OPTIONS (description = 'GCP 프로젝트 ID'),
  project_name  OPTIONS (description = 'GCP 프로젝트 이름'),
  service_name  OPTIONS (description = 'GCP 서비스 이름(예: Compute Engine, BigQuery)'),
  sku_id        OPTIONS (description = 'SKU ID'),
  sku_name      OPTIONS (description = 'SKU 이름(서비스 안의 세부 과금 항목)'),
  usage_unit    OPTIONS (description = '사용량 단위: bytes, byte-seconds, requests, seconds'),
  usage         OPTIONS (description = '사용량 합계(usage_unit 단위)'),
  cost          OPTIONS (description = '비용 합계(청구 통화, 크레딧·조정 포함 최종 비용)')
)
OPTIONS (description = '고객·청구월·사용일·프로젝트·SKU별 비용 합계. 비용 질문의 기본 데이터.')
AS
SELECT customer, invoice_month, usage_date, project_id, project_name, service_name, sku_id, sku_name, usage_unit,
       SUM(usage) AS usage, SUM(cost) AS cost
FROM cost_ontology_raw.billing_cost
GROUP BY customer, invoice_month, usage_date, project_id, project_name, service_name, sku_id, sku_name, usage_unit;

CREATE TABLE IF NOT EXISTS cost_ontology.customer_alias (
  alias    STRING NOT NULL OPTIONS (description = '고객 별칭(예: 한글 회사명)'),
  customer STRING NOT NULL OPTIONS (description = 'daily_cost.customer 값')
)
OPTIONS (description = '고객 별칭. 추가: INSERT cost_ontology.customer_alias VALUES (별칭, 고객 키)');

CREATE OR REPLACE VIEW cost_ontology.customer_name (
  customer OPTIONS (description = 'daily_cost.customer 값'),
  name     OPTIONS (description = '고객 키 또는 별칭'),
  name_key OPTIONS (description = '비교용: 소문자, 공백·_·- 제거')
)
OPTIONS (description = '고객 이름·별칭 → 고객 키. 질문의 고객 이름은 name_key로 찾는다.')
AS
SELECT customer, name, REGEXP_REPLACE(LOWER(name), r'[ _-]', '') AS name_key
FROM (SELECT DISTINCT customer, customer AS name FROM cost_ontology.daily_cost
      UNION DISTINCT SELECT customer, alias FROM cost_ontology.customer_alias);
