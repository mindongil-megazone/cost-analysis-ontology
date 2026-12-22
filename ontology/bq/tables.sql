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

-- p8: 고객 이름·별칭으로 찾은 고객의 daily_cost 행(아래 TVF의 기본 입력)
CREATE OR REPLACE TABLE FUNCTION cost_ontology.customer_cost(p_customer STRING)
OPTIONS (description = '고객 이름·별칭(name_key 비교: 소문자, 공백·_·- 제거)으로 찾은 고객의 daily_cost 행. 고객 비용 질문의 기본 입력.')
AS
SELECT d.*
FROM cost_ontology.daily_cost AS d
WHERE d.customer IN (SELECT customer FROM cost_ontology.customer_name
                     WHERE name_key = REGEXP_REPLACE(LOWER(p_customer), r'[ _-]', ''));

-- p8 v2: 차원 × 지표 격자용 시맨틱 레이어. 선행: ontology/bq/tables.sql, p8/proposed.sql(customer_cost).
-- 목적: 질문 유형마다 예시를 만드는 대신, 필터(기간·서비스·사용일)는 파라미터로, 차원(total·month·service·project·sku·day·week)은 TVF 인자로 받는다.
-- 유진그룹 온톨로지 사례(AWS 블로그, Rule-grounded 질의)에서 가져온 것:
--   규칙을 코드에서 분리해 데이터로 둔다 → cost_rule (임계값을 바꿀 때 SQL을 고치지 않는다)
--   toLower·별칭 강제 탐색 → service_alias + name_key 정규화(고객은 이미 customer_name)
--   0건이면 실제 DISTINCT 값을 보고 다시 → 예시 '서비스·프로젝트 이름 목록' + 지시문 규칙 9
-- 주의: 본문 끝의 ';'은 줄 끝에 둔다.

CREATE TABLE IF NOT EXISTS cost_ontology.service_alias (
  alias        STRING NOT NULL OPTIONS (description = '서비스 약어·별칭(예: GCE, 빅쿼리)'),
  service_name STRING NOT NULL OPTIONS (description = 'daily_cost.service_name 값')
)
OPTIONS (description = '서비스 별칭. 비교는 소문자·공백·_·- 제거. 추가: INSERT cost_ontology.service_alias VALUES (별칭, 서비스 이름)');

INSERT cost_ontology.service_alias (alias, service_name)
SELECT * FROM UNNEST([
  STRUCT('GCE' AS alias, 'Compute Engine' AS service_name), ('GCS', 'Cloud Storage'), ('BQ', 'BigQuery'),
  ('GKE', 'Kubernetes Engine'), ('GAE', 'App Engine'), ('Pub/Sub', 'Cloud Pub/Sub'), ('KMS', 'Cloud Key Management Service (KMS)'),
  ('Memorystore', 'Cloud Memorystore for Redis'), ('Cloud Functions', 'Cloud Run Functions'),
  ('빅쿼리', 'BigQuery'), ('컴퓨트 엔진', 'Compute Engine'), ('버텍스', 'Vertex AI')])
WHERE NOT EXISTS (SELECT 1 FROM cost_ontology.service_alias);

CREATE TABLE IF NOT EXISTS cost_ontology.cost_rule (
  rule   STRING  NOT NULL OPTIONS (description = '규칙: new(신규) | surge(급증)'),
  param  STRING  NOT NULL OPTIONS (description = '임계값 이름'),
  value  FLOAT64 NOT NULL,
  source STRING           OPTIONS (description = '근거 문서')
)
OPTIONS (description = '업무 규칙 임계값. customer_item_mom이 읽는다. 바꿀 때는 UPDATE만 하면 된다(SQL 수정 없음). OKF 규칙 문서도 같이 바꾼다.');

INSERT cost_ontology.cost_rule (rule, param, value, source)
SELECT * FROM UNNEST([
  STRUCT('new' AS rule, 'prev_max' AS param, 10000.0 AS value, 'okf rules/new-item.md' AS source),
  ('new', 'cur_min', 500000, 'okf rules/new-item.md'), ('new', 'share_min', 0.002, 'okf rules/new-item.md'),
  ('surge', 'prev_min', 10000, 'okf rules/surge.md'), ('surge', 'ratio_min', 0.3, 'okf rules/surge.md'),
  ('surge', 'diff_min', 1000000, 'okf rules/surge.md'), ('surge', 'share_min', 0.005, 'okf rules/surge.md')])
WHERE NOT EXISTS (SELECT 1 FROM cost_ontology.cost_rule);

-- 빈 문자열 '' 또는 NULL = 조건 없음. 월 YYYY-MM, 일 YYYY-MM-DD. 형식이 틀리면 PARSE_DATE 오류(0건으로 숨기지 않음).
-- 기간: from·to 둘 다 '' = 전체, from만 = 그 달, to만 = 그 달까지.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.cost_scope(p_customer STRING, p_month_from STRING, p_month_to STRING, p_service STRING, p_date_from STRING, p_date_to STRING)
OPTIONS (description = '고객(별칭 가능)의 daily_cost 행을 청구월 범위·서비스(별칭·대소문자 무시)·사용일 범위로 거른다. 빈 문자열은 조건 없음.')
AS
SELECT d.*
FROM cost_ontology.customer_cost(p_customer) AS d
WHERE (IFNULL(p_month_from, '') = '' OR d.invoice_month >= PARSE_DATE('%Y-%m', NULLIF(p_month_from, '')))
  AND ((IFNULL(p_month_from, '') = '' AND IFNULL(p_month_to, '') = '')
       OR d.invoice_month <= PARSE_DATE('%Y-%m', COALESCE(NULLIF(p_month_to, ''), NULLIF(p_month_from, ''))))
  AND (IFNULL(p_service, '') = ''
       OR REGEXP_REPLACE(LOWER(d.service_name), r'[ _-]', '') IN (
            SELECT REGEXP_REPLACE(LOWER(p_service), r'[ _-]', '')
            UNION ALL
            SELECT REGEXP_REPLACE(LOWER(service_name), r'[ _-]', '') FROM cost_ontology.service_alias
            WHERE REGEXP_REPLACE(LOWER(alias), r'[ _-]', '') = REGEXP_REPLACE(LOWER(p_service), r'[ _-]', '')))
  AND (IFNULL(p_date_from, '') = '' OR d.usage_date >= PARSE_DATE('%Y-%m-%d', NULLIF(p_date_from, '')))
  AND (IFNULL(p_date_to, '') = '' OR d.usage_date <= PARSE_DATE('%Y-%m-%d', NULLIF(p_date_to, '')));

-- p_dim: total | month | service | project | sku | day | week(월요일 시작). 그 외는 오류.
-- share_pct = 결과 안 비중, cum_share_pct = 비용 큰 순 누적 비중, total_share_pct = 서비스 조건을 뺀 같은 기간 전체 대비 비중, cost_rank = 비용 큰 순 순위.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.cost_by(p_customer STRING, p_dim STRING, p_month_from STRING, p_month_to STRING, p_service STRING, p_date_from STRING, p_date_to STRING)
OPTIONS (description = '고객 비용을 차원(total·month·service·project·sku·day·week)별로 합산하고 비중·누적 비중·전체 대비 비중·순위를 붙인다. 필터는 cost_scope와 같다.')
AS
WITH s AS (
  SELECT * FROM cost_ontology.cost_scope(p_customer, p_month_from, p_month_to, p_service, p_date_from, p_date_to)
  WHERE IF(p_dim IN ('total', 'month', 'service', 'project', 'sku', 'day', 'week'), TRUE, ERROR(CONCAT('p_dim 값 오류: ', IFNULL(p_dim, 'NULL'))))),
g AS (
  SELECT CASE p_dim WHEN 'total' THEN 'total'
                    WHEN 'month' THEN FORMAT_DATE('%Y-%m', invoice_month)
                    WHEN 'service' THEN service_name
                    WHEN 'project' THEN project_id
                    WHEN 'sku' THEN sku_name
                    WHEN 'day' THEN FORMAT_DATE('%Y-%m-%d', usage_date)
                    WHEN 'week' THEN FORMAT_DATE('%Y-%m-%d', DATE_TRUNC(usage_date, WEEK(MONDAY))) END AS item,
         IF(p_dim IN ('service', 'sku'), service_name, NULL) AS service_name,
         IF(p_dim = 'project', project_name, NULL) AS project_name,
         IF(p_dim = 'sku', usage_unit, NULL) AS usage_unit,
         SUM(cost) AS cost, SUM(usage) AS usage
  FROM s GROUP BY 1, 2, 3, 4),
t AS (SELECT SUM(cost) AS total FROM cost_ontology.cost_scope(p_customer, p_month_from, p_month_to, '', p_date_from, p_date_to))
SELECT item, service_name, project_name, usage_unit, cost, IF(p_dim = 'sku', usage, NULL) AS usage,
       SAFE_DIVIDE(cost, SUM(cost) OVER ()) * 100 AS share_pct,
       SAFE_DIVIDE(SUM(cost) OVER (ORDER BY cost DESC, item, service_name, project_name ROWS UNBOUNDED PRECEDING), SUM(cost) OVER ()) * 100 AS cum_share_pct,
       SAFE_DIVIDE(cost, t.total) * 100 AS total_share_pct,
       ROW_NUMBER() OVER (ORDER BY cost DESC, item, service_name, project_name) AS cost_rank
FROM g, t;

-- 청구월 기준 전월 대비. level = service | sku | project. p_service = '' 이면 전체.
-- 신규·급증 판정은 service·sku에만, 총비용(total)은 서비스 조건과 관계없이 그 달 고객 전체. 임계값은 cost_rule.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.customer_item_mom(p_customer STRING, p_month STRING, p_service STRING)
OPTIONS (description = '청구월 기준 서비스·SKU·프로젝트별 전월 대비 증감과 신규(is_new)·급증(is_surge) 판정(임계값: cost_rule). 전월 데이터가 없으면 has_prev = FALSE.')
AS
WITH b AS (
  SELECT * FROM cost_ontology.customer_cost(p_customer)
  WHERE invoice_month IN (PARSE_DATE('%Y-%m', p_month), DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH))),
f AS (
  SELECT * FROM cost_ontology.cost_scope(p_customer, FORMAT_DATE('%Y-%m', DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH)), p_month, p_service, '', '')),
i AS (
  SELECT 'service' AS level, service_name, service_name AS item, invoice_month, cost FROM f
  UNION ALL
  SELECT 'sku' AS level, service_name, sku_name AS item, invoice_month, cost FROM f
  UNION ALL
  SELECT 'project' AS level, CAST(NULL AS STRING), project_id AS item, invoice_month, cost FROM f),
a AS (
  SELECT level, service_name, item,
         SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), cost, 0)) AS cur,
         SUM(IF(invoice_month < PARSE_DATE('%Y-%m', p_month), cost, 0)) AS prev
  FROM i GROUP BY level, service_name, item),
t AS (
  SELECT SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), cost, 0)) AS total,
         COUNTIF(invoice_month < PARSE_DATE('%Y-%m', p_month)) > 0 AS has_prev
  FROM b),
r AS (
  SELECT MAX(IF(rule = 'new' AND param = 'prev_max', value, NULL)) AS new_prev_max,
         MAX(IF(rule = 'new' AND param = 'cur_min', value, NULL)) AS new_cur_min,
         MAX(IF(rule = 'new' AND param = 'share_min', value, NULL)) AS new_share_min,
         MAX(IF(rule = 'surge' AND param = 'prev_min', value, NULL)) AS surge_prev_min,
         MAX(IF(rule = 'surge' AND param = 'ratio_min', value, NULL)) AS surge_ratio_min,
         MAX(IF(rule = 'surge' AND param = 'diff_min', value, NULL)) AS surge_diff_min,
         MAX(IF(rule = 'surge' AND param = 'share_min', value, NULL)) AS surge_share_min
  FROM cost_ontology.cost_rule)
SELECT level, service_name, item, prev, cur, cur - prev AS diff, SAFE_DIVIDE(cur - prev, prev) AS diff_ratio, total, has_prev,
       level != 'project' AND has_prev AND prev < r.new_prev_max AND cur >= GREATEST(r.new_cur_min, total * r.new_share_min) AS is_new,
       level != 'project' AND has_prev AND prev >= r.surge_prev_min AND SAFE_DIVIDE(cur - prev, prev) >= r.surge_ratio_min
                          AND cur - prev >= GREATEST(r.surge_diff_min, total * r.surge_share_min) AS is_surge
FROM a, t, r;
