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
  rule   STRING  NOT NULL OPTIONS (description = '규칙: new(신규) | surge(급증) | drop(급감) | signal(활성 신호) | offer(제안 점수·우선순위) | expand(확장 제안) | gemini(Gemini 구성)'),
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

ALTER TABLE cost_ontology.cost_rule ALTER COLUMN rule SET OPTIONS (description = '규칙: new(신규) | surge(급증) | drop(급감) | signal(활성 신호) | offer(제안 점수·우선순위) | expand(확장 제안) | gemini(Gemini 구성)');

-- p9: 신호·제안 판정 규칙 임계값. (rule, param)이 없을 때만 넣는다. 원본은 비공개 OKF 규칙 문서(settings), 바꿀 때는 OKF → load_okf.py.
INSERT cost_ontology.cost_rule (rule, param, value, source)
SELECT * FROM UNNEST([
  STRUCT('drop' AS rule, 'ratio_min' AS param, 0.3 AS value, 'okf rules/drop.md' AS source),
  ('signal', 'share_min', 0.003, 'okf rules/active-signal.md'),
  ('offer', 'bonus_surge', 8, 'okf rules/offer-score.md'), ('offer', 'bonus_new', 6, 'okf rules/offer-score.md'),
  ('offer', 'bonus_rising', 4, 'okf rules/offer-score.md'), ('offer', 'grow_cap', 10, 'okf rules/offer-score.md'),
  ('offer', 'kw_per', 5, 'okf rules/offer-score.md'), ('offer', 'kw_cap', 20, 'okf rules/offer-score.md'),
  ('offer', 'always_min', 3, 'okf rules/offer-score.md'),
  ('offer', 'high_min', 10, 'okf rules/offer-priority.md'), ('offer', 'high_max', 3, 'okf rules/offer-priority.md'),
  ('offer', 'mid_min', 5, 'okf rules/offer-priority.md'), ('offer', 'diversify', 3, 'okf rules/offer-priority.md'),
  ('expand', 'share_cap', 30, 'okf rules/expand-score.md'), ('expand', 'share_min', 0.01, 'okf rules/expand-score.md'),
  ('expand', 'proj_abs', 100000, 'okf rules/expand-score.md'), ('expand', 'proj_share', 0.0005, 'okf rules/expand-score.md'),
  ('expand', 'absent_bonus', 8, 'okf rules/expand-score.md'), ('expand', 'absent_used', 2, 'okf rules/expand-score.md'),
  ('expand', 'hint_per', 2, 'okf rules/expand-score.md'), ('expand', 'hint_cap', 6, 'okf rules/expand-score.md'),
  ('gemini', 'min_abs', 100000, 'okf rules/gemini-mix.md'), ('gemini', 'min_share', 0.002, 'okf rules/gemini-mix.md'),
  ('gemini', 'pro_ratio', 0.3, 'okf rules/gemini-mix.md'), ('gemini', 'opt_bonus', 3, 'okf rules/gemini-mix.md'),
  ('gemini', 'tune_bonus', 2, 'okf rules/gemini-mix.md')]) AS n
WHERE NOT EXISTS (SELECT 1 FROM cost_ontology.cost_rule AS c WHERE c.rule = n.rule AND c.param = n.param);

-- p9: 신호·제안 카탈로그. 공개 레포에는 빈 표만 둔다. 내용은 비공개 OKF catalog/*.yaml → load_okf.py가 통째로 다시 쓴다.
CREATE TABLE IF NOT EXISTS cost_ontology.signal (
  id              STRING NOT NULL OPTIONS (description = '신호 id'),
  ord             INT64           OPTIONS (description = '카탈로그 순서'),
  name            STRING          OPTIONS (description = '신호 이름(예: BigQuery 스토리지)'),
  category        STRING          OPTIONS (description = '분야(예: 데이터 분석)'),
  service         STRING          OPTIONS (description = '서비스 이름 정규식(대소문자 무시)'),
  sku             STRING          OPTIONS (description = 'SKU 이름 정규식(대소문자 무시). service와 함께 있으면 AND'),
  sku_exclude     STRING          OPTIONS (description = '이 정규식에 맞는 SKU는 제외'),
  service_exclude STRING          OPTIONS (description = '이 정규식에 맞는 서비스는 제외')
)
OPTIONS (description = '기술 사용 신호 카탈로그: 청구 서비스·SKU 이름 정규식. 한 비용 행이 여러 신호에 잡힐 수 있다.');

CREATE TABLE IF NOT EXISTS cost_ontology.offer (
  id                 STRING NOT NULL OPTIONS (description = '제안 id'),
  ord                INT64           OPTIONS (description = '카탈로그 순서. 점수가 같으면 앞 순서가 먼저'),
  kind               STRING          OPTIONS (description = 'optimize(비용 최적화) | expand(확장·신규 기술)'),
  title              STRING          OPTIONS (description = '제안 제목'),
  category           STRING          OPTIONS (description = '분야'),
  hypothesis         STRING          OPTIONS (description = '가설(내부 전용)'),
  support            STRING          OPTIONS (description = '우리가 지원할 내용'),
  techs              ARRAY<STRING>   OPTIONS (description = '관련 Google Cloud 기술'),
  questions          ARRAY<STRING>   OPTIONS (description = '미팅 질문(내부 전용)'),
  jd_keywords        ARRAY<STRING>   OPTIONS (description = '고객사 조사 키워드. customer_research에 있으면 가산'),
  always             BOOL            OPTIONS (description = 'TRUE면 신호와 무관하게 포함'),
  requires_min_share FLOAT64         OPTIONS (description = 'expand: 선행 신호 비중 하한(NULL이면 cost_rule expand.share_min)'),
  requires_min_cost  FLOAT64         OPTIONS (description = 'expand: 선행 신호 비용 하한(NULL이면 0)'),
  absent_bonus       FLOAT64         OPTIONS (description = 'expand: 후속 서비스 ₩0 가산(NULL이면 cost_rule expand.absent_bonus)'),
  next_why           STRING          OPTIONS (description = 'expand: 후속 서비스가 ₩0일 때 제안 이유'),
  hint_regex         STRING          OPTIONS (description = 'expand: 프로젝트 이름 단서 정규식'),
  gate_regex         STRING          OPTIONS (description = 'expand: 선행 비용 없이도 제안하는 프로젝트 이름 정규식'),
  hook               STRING          OPTIONS (description = '추가 계산: gemini_mix')
)
OPTIONS (description = '지원 제안 카탈로그. offer_signal로 신호와 연결된다.');

CREATE TABLE IF NOT EXISTS cost_ontology.offer_signal (
  offer_id  STRING NOT NULL,
  signal_id STRING NOT NULL,
  role      STRING NOT NULL OPTIONS (description = 'signal(optimize 연결) | requires(expand 선행) | absent(expand 후속, ₩0이면 가산) | gate(expand 프로젝트 이름 단서용)')
)
OPTIONS (description = '제안 ↔ 신호 연결.');

CREATE TABLE IF NOT EXISTS cost_ontology.customer_research (
  customer   STRING NOT NULL OPTIONS (description = 'daily_cost.customer 값'),
  keyword    STRING NOT NULL OPTIONS (description = '고객사 조사 키워드(채용공고·뉴스)'),
  source_url STRING          OPTIONS (description = '출처 URL. 없으면 가산하지 않음'),
  synced_at  TIMESTAMP
)
OPTIONS (description = '고객사 조사 키워드 사본. 원본은 KC 고객 프로필 엔트리. 비어 있으면 조사 가산 0.');

-- 신호 ↔ (서비스, SKU) 쌍. 신호 판정은 서비스·SKU 이름에만 달려 있어 쌍 단위로 한 번만 정규식을 돌린다.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.signal_match(p_customer STRING, p_month STRING)
OPTIONS (description = '기준월 포함 3개월 고객 비용의 (service_name, sku_name) 쌍 중 신호 정규식에 맞는 쌍. 신호가 없으면 0건.')
AS
WITH p AS (
  SELECT DISTINCT service_name, sku_name FROM cost_ontology.customer_cost(p_customer)
  WHERE invoice_month BETWEEN DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 2 MONTH) AND PARSE_DATE('%Y-%m', p_month))
SELECT s.id AS signal_id, p.service_name, p.sku_name
FROM p CROSS JOIN cost_ontology.signal AS s
WHERE (IFNULL(s.service, '') != '' OR IFNULL(s.sku, '') != '')
  AND (IFNULL(s.service, '') = '' OR IFNULL(REGEXP_CONTAINS(p.service_name, CONCAT('(?i)', s.service)), FALSE))
  AND (IFNULL(s.sku, '') = '' OR IFNULL(REGEXP_CONTAINS(p.sku_name, CONCAT('(?i)', s.sku)), FALSE))
  AND NOT (IFNULL(s.sku_exclude, '') != '' AND IFNULL(REGEXP_CONTAINS(p.sku_name, CONCAT('(?i)', s.sku_exclude)), FALSE))
  AND NOT (IFNULL(s.service_exclude, '') != '' AND IFNULL(REGEXP_CONTAINS(p.service_name, CONCAT('(?i)', s.service_exclude)), FALSE));

-- 청구월 기준 최근 3개월 증감과 판정. level = service | sku | project | signal(item = 신호 id). customer_item_mom·signal_hit가 같은 판정을 쓰도록 한 곳에 둔다.
-- 판정은 project에는 하지 않는다. 총비용(total)은 서비스 조건과 관계없이 그 달 고객 전체. 임계값은 cost_rule.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.item_change(p_customer STRING, p_month STRING, p_service STRING)
OPTIONS (description = '청구월 기준 서비스·SKU·프로젝트·신호별 최근 3개월(prev2, prev, cur) 비용과 신규·급증·연속 증가·급감 판정(임계값: cost_rule).')
AS
WITH b AS (
  SELECT invoice_month, cost FROM cost_ontology.customer_cost(p_customer)
  WHERE invoice_month BETWEEN DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 2 MONTH) AND PARSE_DATE('%Y-%m', p_month)),
f AS (
  SELECT * FROM cost_ontology.cost_scope(p_customer, FORMAT_DATE('%Y-%m', DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 2 MONTH)), p_month, p_service, '', '')),
i AS (
  SELECT 'service' AS level, service_name, service_name AS item, invoice_month, cost FROM f
  UNION ALL
  SELECT 'sku' AS level, service_name, sku_name AS item, invoice_month, cost FROM f
  UNION ALL
  SELECT 'project' AS level, CAST(NULL AS STRING), project_id AS item, invoice_month, cost FROM f
  UNION ALL
  SELECT 'signal' AS level, CAST(NULL AS STRING), m.signal_id AS item, f.invoice_month, f.cost
  FROM f JOIN cost_ontology.signal_match(p_customer, p_month) AS m
    ON f.service_name IS NOT DISTINCT FROM m.service_name AND f.sku_name IS NOT DISTINCT FROM m.sku_name),
a AS (
  SELECT level, service_name, item,
         SUM(IF(invoice_month = DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 2 MONTH), cost, 0)) AS prev2,
         SUM(IF(invoice_month = DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH), cost, 0)) AS prev,
         SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), cost, 0)) AS cur
  FROM i GROUP BY level, service_name, item),
t AS (
  SELECT SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), cost, 0)) AS total,
         COUNTIF(invoice_month = DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH)) > 0 AS has_prev,
         COUNTIF(invoice_month = DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 2 MONTH)) > 0 AS has_prev2
  FROM b),
r AS (
  SELECT MAX(IF(rule = 'new' AND param = 'prev_max', value, NULL)) AS new_prev_max,
         MAX(IF(rule = 'new' AND param = 'cur_min', value, NULL)) AS new_cur_min,
         MAX(IF(rule = 'new' AND param = 'share_min', value, NULL)) AS new_share_min,
         MAX(IF(rule = 'surge' AND param = 'prev_min', value, NULL)) AS surge_prev_min,
         MAX(IF(rule = 'surge' AND param = 'ratio_min', value, NULL)) AS surge_ratio_min,
         MAX(IF(rule = 'surge' AND param = 'diff_min', value, NULL)) AS surge_diff_min,
         MAX(IF(rule = 'surge' AND param = 'share_min', value, NULL)) AS surge_share_min,
         MAX(IF(rule = 'drop' AND param = 'ratio_min', value, NULL)) AS drop_ratio_min
  FROM cost_ontology.cost_rule),
x AS (
  SELECT a.*, t.total, t.has_prev, t.has_prev2, r.drop_ratio_min,
         GREATEST(r.surge_diff_min, t.total * r.surge_share_min) AS surge_floor,
         a.level != 'project' AND t.has_prev AND a.prev < r.new_prev_max AND a.cur >= GREATEST(r.new_cur_min, t.total * r.new_share_min) AS is_new,
         a.level != 'project' AND t.has_prev AND a.prev >= r.surge_prev_min AND SAFE_DIVIDE(a.cur - a.prev, a.prev) >= r.surge_ratio_min
           AND a.cur - a.prev >= GREATEST(r.surge_diff_min, t.total * r.surge_share_min) AS is_surge
  FROM a, t, r)
SELECT level, service_name, item, prev2, prev, cur, cur - prev AS diff, SAFE_DIVIDE(cur - prev, prev) AS diff_ratio, total, has_prev, has_prev2,
       is_new, is_surge,
       level != 'project' AND has_prev2 AND prev2 < prev AND prev < cur AND cur - prev2 >= surge_floor AND NOT is_surge AND NOT is_new AS is_rising,
       level != 'project' AND has_prev AND prev > 0 AND SAFE_DIVIDE(cur - prev, prev) <= -drop_ratio_min AND cur - prev <= -surge_floor AS is_drop
FROM x;

-- 청구월 기준 전월 대비. level = service | sku | project. p_service = '' 이면 전체. 계산은 item_change.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.customer_item_mom(p_customer STRING, p_month STRING, p_service STRING)
OPTIONS (description = '청구월 기준 서비스·SKU·프로젝트별 전월 대비 증감과 신규(is_new)·급증(is_surge)·연속 증가(is_rising, 3개월)·급감(is_drop) 판정(임계값: cost_rule). 전월 데이터가 없으면 has_prev = FALSE.')
AS
SELECT level, service_name, item, prev, cur, diff, diff_ratio, total, has_prev, is_new, is_surge, prev2, has_prev2, is_rising, is_drop
FROM cost_ontology.item_change(p_customer, p_month, p_service)
WHERE level != 'signal';

-- 기준월 기술 신호. 3개월 합계가 0 이하인 신호는 뺀다. active = 비중 ≥ cost_rule signal.share_min 또는 급증·신규·연속 증가.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.signal_hit(p_customer STRING, p_month STRING)
OPTIONS (description = '고객의 기준월 기술 신호별 비용(최근 3개월)·비중·판정(신규·급증·연속 증가·급감)·활성 여부. 신호 정의는 signal 표.')
AS
SELECT s.id AS signal_id, s.name, s.category, x.prev2, x.prev, x.cur, x.diff, x.diff_ratio,
       IFNULL(SAFE_DIVIDE(x.cur, x.total), 0) AS share, x.is_new, x.is_surge, x.is_rising, x.is_drop,
       IFNULL(SAFE_DIVIDE(x.cur, x.total), 0) >= r.share_min OR x.is_surge OR x.is_new OR x.is_rising AS active,
       x.total
FROM cost_ontology.item_change(p_customer, p_month, '') AS x
JOIN cost_ontology.signal AS s ON s.id = x.item
CROSS JOIN (SELECT MAX(IF(rule = 'signal' AND param = 'share_min', value, NULL)) AS share_min FROM cost_ontology.cost_rule) AS r
WHERE x.level = 'signal' AND x.prev2 + x.prev + x.cur > 0;

-- 기준월 지원 제안과 추천 순서. 점수·우선순위·가설·질문은 내부 전용 열(고객용 쿼리는 SELECT하지 않음).
-- optimize: 활성 연결 신호 합집합 비용 비중 + 증가 + 판정 가산 + 조사 가산 (+ Gemini Pro 비중), always는 최소점.
-- expand: 선행(requires) 비중 + 증가 + 판정 가산 + 후속(absent) ₩0 가산 + 프로젝트 이름 단서 + Gemini 튜닝 + 조사 가산.
-- 순서: 구분별 점수(소수 1자리) 큰 순, 같으면 카탈로그 순. expand 앞 3개는 분야당 1개. 높음 = 구분별 앞에서 high_max개까지 점수 ≥ high_min.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.offer_hit(p_customer STRING, p_month STRING)
OPTIONS (description = '고객의 기준월 지원 제안: 구분(kind)·추천 순서(rec_rank)·제목·support·techs·근거 신호·관련 비용. score·priority·hypothesis·questions는 내부 전용.')
AS
WITH r AS (
  SELECT MAX(IF(rule = 'offer' AND param = 'bonus_surge', value, NULL)) AS b_surge,
         MAX(IF(rule = 'offer' AND param = 'bonus_new', value, NULL)) AS b_new,
         MAX(IF(rule = 'offer' AND param = 'bonus_rising', value, NULL)) AS b_rising,
         MAX(IF(rule = 'offer' AND param = 'grow_cap', value, NULL)) AS grow_cap,
         MAX(IF(rule = 'offer' AND param = 'kw_per', value, NULL)) AS kw_per,
         MAX(IF(rule = 'offer' AND param = 'kw_cap', value, NULL)) AS kw_cap,
         MAX(IF(rule = 'offer' AND param = 'always_min', value, NULL)) AS always_min,
         MAX(IF(rule = 'offer' AND param = 'high_min', value, NULL)) AS high_min,
         MAX(IF(rule = 'offer' AND param = 'high_max', value, NULL)) AS high_max,
         MAX(IF(rule = 'offer' AND param = 'mid_min', value, NULL)) AS mid_min,
         MAX(IF(rule = 'offer' AND param = 'diversify', value, NULL)) AS diversify,
         MAX(IF(rule = 'expand' AND param = 'share_cap', value, NULL)) AS x_share_cap,
         MAX(IF(rule = 'expand' AND param = 'share_min', value, NULL)) AS x_share_min,
         MAX(IF(rule = 'expand' AND param = 'proj_abs', value, NULL)) AS x_proj_abs,
         MAX(IF(rule = 'expand' AND param = 'proj_share', value, NULL)) AS x_proj_share,
         MAX(IF(rule = 'expand' AND param = 'absent_bonus', value, NULL)) AS x_absent_bonus,
         MAX(IF(rule = 'expand' AND param = 'absent_used', value, NULL)) AS x_absent_used,
         MAX(IF(rule = 'expand' AND param = 'hint_per', value, NULL)) AS x_hint_per,
         MAX(IF(rule = 'expand' AND param = 'hint_cap', value, NULL)) AS x_hint_cap,
         MAX(IF(rule = 'gemini' AND param = 'min_abs', value, NULL)) AS g_min_abs,
         MAX(IF(rule = 'gemini' AND param = 'min_share', value, NULL)) AS g_min_share,
         MAX(IF(rule = 'gemini' AND param = 'pro_ratio', value, NULL)) AS g_pro_ratio,
         MAX(IF(rule = 'gemini' AND param = 'opt_bonus', value, NULL)) AS g_opt_bonus,
         MAX(IF(rule = 'gemini' AND param = 'tune_bonus', value, NULL)) AS g_tune_bonus
  FROM cost_ontology.cost_rule),
c AS (
  SELECT invoice_month, service_name, sku_name, cost,
         COALESCE(NULLIF(project_name, ''), NULLIF(project_id, ''), '(프로젝트 없음)') AS project_name
  FROM cost_ontology.customer_cost(p_customer)
  WHERE invoice_month BETWEEN DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH) AND PARSE_DATE('%Y-%m', p_month)),
t AS (SELECT SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), cost, 0)) AS total FROM c),
sh AS (SELECT * FROM cost_ontology.signal_hit(p_customer, p_month)),
pm AS (SELECT * FROM cost_ontology.signal_match(p_customer, p_month)),
-- 제안별 신호 집합: optimize = 활성 연결 신호, expand requires = 있는 선행 신호, gate = 있든 없든
mem AS (
  SELECT os.offer_id, os.role, os.signal_id
  FROM cost_ontology.offer_signal AS os JOIN cost_ontology.offer AS o ON o.id = os.offer_id JOIN sh ON sh.signal_id = os.signal_id
  WHERE (o.kind = 'optimize' AND os.role = 'signal' AND sh.active) OR (o.kind = 'expand' AND os.role = 'requires')
  UNION ALL
  SELECT offer_id, role, signal_id FROM cost_ontology.offer_signal WHERE role = 'gate'),
-- 신호 합집합(같은 비용 행은 한 번만) = 쌍 단위 DISTINCT
up AS (SELECT DISTINCT mem.offer_id, mem.role, pm.service_name, pm.sku_name FROM mem JOIN pm ON pm.signal_id = mem.signal_id),
uc AS (
  SELECT up.offer_id, up.role,
         SUM(IF(c.invoice_month = PARSE_DATE('%Y-%m', p_month), c.cost, 0)) AS cur,
         SUM(IF(c.invoice_month < PARSE_DATE('%Y-%m', p_month), c.cost, 0)) AS prev
  FROM up JOIN c ON c.service_name IS NOT DISTINCT FROM up.service_name AND c.sku_name IS NOT DISTINCT FROM up.sku_name
  GROUP BY 1, 2),
-- 프로젝트 이름 단서: requires 합집합 → hint_regex, gate 합집합 → gate_regex. 기준월 프로젝트 비용 ≥ 하한, 비용 큰 순 3개까지
pj AS (
  SELECT up.offer_id, up.role, c.project_name, SUM(c.cost) AS cost
  FROM up JOIN c ON c.service_name IS NOT DISTINCT FROM up.service_name AND c.sku_name IS NOT DISTINCT FROM up.sku_name
  WHERE up.role IN ('requires', 'gate') AND c.invoice_month = PARSE_DATE('%Y-%m', p_month)
  GROUP BY 1, 2, 3),
ph AS (
  SELECT offer_id, role, COUNT(*) AS n, SUM(cost) AS cost FROM (
    SELECT pj.*, ROW_NUMBER() OVER (PARTITION BY pj.offer_id, pj.role ORDER BY pj.cost DESC, pj.project_name) AS rn
    FROM pj JOIN cost_ontology.offer AS o ON o.id = pj.offer_id, t, r
    WHERE pj.cost >= GREATEST(r.x_proj_abs, t.total * r.x_proj_share)
      AND IFNULL(REGEXP_CONTAINS(pj.project_name, CONCAT('(?i)', IF(pj.role = 'gate', o.gate_regex, o.hint_regex))), FALSE))
  WHERE rn <= 3 GROUP BY 1, 2),
fl AS (
  SELECT mem.offer_id, mem.role,
         MAX(CASE WHEN sh.is_surge THEN r.b_surge WHEN sh.is_new THEN r.b_new WHEN sh.is_rising THEN r.b_rising ELSE 0 END) AS bonus,
         LOGICAL_OR(sh.is_surge OR sh.is_new) AS flagged,
         LOGICAL_OR(sh.cur > 0) AS present,
         ARRAY_AGG(sh.name ORDER BY sh.cur DESC) AS names
  FROM mem JOIN sh ON sh.signal_id = mem.signal_id, r
  WHERE mem.role IN ('signal', 'requires') GROUP BY 1, 2),
ab AS (
  SELECT os.offer_id, SUM(IFNULL(sh.cur, 0)) AS ab_cost
  FROM cost_ontology.offer_signal AS os LEFT JOIN sh ON sh.signal_id = os.signal_id
  WHERE os.role = 'absent' GROUP BY 1),
rt AS (
  SELECT LOWER(STRING_AGG(keyword, ' ')) AS rtext FROM cost_ontology.customer_research
  WHERE IFNULL(source_url, '') != ''
    AND customer IN (SELECT customer FROM cost_ontology.customer_name WHERE name_key = REGEXP_REPLACE(LOWER(p_customer), r'[ _-]', ''))),
kw AS (
  SELECT o.id AS offer_id, (SELECT COUNTIF(IFNULL(rt.rtext, '') != '' AND STRPOS(rt.rtext, LOWER(k)) > 0) FROM UNNEST(o.jd_keywords) AS k) AS kw_n
  FROM cost_ontology.offer AS o CROSS JOIN rt),
-- Gemini 구성(hook gemini_mix): genai_gemini 신호 기준월 비용 중 Pro SKU 비중, Vertex AI·Gemini API 튜닝 SKU 비용
-- ponytail: 신호 id·SKU 정규식은 SQL 상수. Gemini 모델 이름 체계가 바뀌면 여기와 OKF rules/gemini-mix.md를 같이 고친다.
gm AS (
  SELECT SUM(IF(g.signal_id IS NOT NULL, c.cost, 0)) AS g,
         SUM(IF(g.signal_id IS NOT NULL AND REGEXP_CONTAINS(c.sku_name, r'(?i)Gemini[\w .\-]*\bPro\b'), c.cost, 0)) AS pro,
         SUM(IF(REGEXP_CONTAINS(c.service_name, r'(?i)Vertex AI|Gemini API') AND REGEXP_CONTAINS(c.sku_name, r'(?i)Tuning|Tuned'), c.cost, 0)) AS tune
  FROM c LEFT JOIN (SELECT * FROM pm WHERE signal_id = 'genai_gemini') AS g
    ON c.service_name IS NOT DISTINCT FROM g.service_name AND c.sku_name IS NOT DISTINCT FROM g.sku_name
  WHERE c.invoice_month = PARSE_DATE('%Y-%m', p_month)),
gx AS (
  SELECT IFNULL(gm.g, 0) > 0 AND gm.g >= GREATEST(r.g_min_abs, t.total * r.g_min_share) AS on_,
         IFNULL(SAFE_DIVIDE(gm.pro, gm.g) >= r.g_pro_ratio, FALSE) AS pro_hi, IFNULL(gm.tune, 0) > 0 AS tuned
  FROM gm, r, t),
opt AS (
  SELECT o.id, o.ord, o.kind, o.title, o.category, o.support, o.techs, o.hypothesis, o.questions,
         IFNULL(f.names, []) AS signal_names, IFNULL(u.cur, 0) AS related_cost,
         IF(f.offer_id IS NULL, 0,
            IFNULL(SAFE_DIVIDE(IFNULL(u.cur, 0), t.total) * 100, 0)
            + LEAST(r.grow_cap, IFNULL(SAFE_DIVIDE(GREATEST(0, IFNULL(u.cur, 0) - IFNULL(u.prev, 0)), t.total) * 100, 0)) + f.bonus)
         + LEAST(r.kw_cap, r.kw_per * kw.kw_n)
         + IF(o.hook = 'gemini_mix' AND f.offer_id IS NOT NULL AND gx.on_ AND gx.pro_hi, r.g_opt_bonus, 0) AS raw,
         IFNULL(o.always, FALSE) AS always
  FROM cost_ontology.offer AS o
  LEFT JOIN uc AS u ON u.offer_id = o.id AND u.role = 'signal'
  LEFT JOIN fl AS f ON f.offer_id = o.id AND f.role = 'signal'
  JOIN kw ON kw.offer_id = o.id
  CROSS JOIN t CROSS JOIN r CROSS JOIN gx
  WHERE o.kind = 'optimize' AND (f.offer_id IS NOT NULL OR IFNULL(o.always, FALSE))),
ex AS (
  SELECT o.*, IFNULL(u.cur, 0) AS rc, IFNULL(u.cur, 0) - IFNULL(u.prev, 0) AS grow, SAFE_DIVIDE(IFNULL(u.cur, 0), t.total) AS share,
         IFNULL(g.n, 0) AS gate_n, IFNULL(g.cost, 0) AS gate_cost, IFNULL(h.n, 0) AS hint_n,
         IFNULL(f.flagged, FALSE) AS flagged, IFNULL(f.present, FALSE) AS present, IFNULL(f.bonus, 0) AS bonus, f.names,
         ab.offer_id IS NOT NULL AS has_absent, ab.ab_cost, kw.kw_n, t.total
  FROM cost_ontology.offer AS o
  LEFT JOIN uc AS u ON u.offer_id = o.id AND u.role = 'requires'
  LEFT JOIN fl AS f ON f.offer_id = o.id AND f.role = 'requires'
  LEFT JOIN ph AS g ON g.offer_id = o.id AND g.role = 'gate'
  LEFT JOIN ph AS h ON h.offer_id = o.id AND h.role = 'requires'
  LEFT JOIN ab ON ab.offer_id = o.id
  JOIN kw ON kw.offer_id = o.id
  CROSS JOIN t
  WHERE o.kind = 'expand' AND IFNULL(t.total, 0) != 0 AND (f.offer_id IS NOT NULL OR IFNULL(g.n, 0) > 0)),
xp AS (
  SELECT ex.id, ex.ord, ex.kind, ex.title, ex.category, ex.support, ex.techs, ex.hypothesis, ex.questions,
         IFNULL(ex.names, []) AS signal_names,
         IF(ex.gate_n > 0 AND (NOT ex.present OR ex.rc < IFNULL(ex.requires_min_cost, 0)), ex.gate_cost, ex.rc) AS related_cost,
         LEAST(r.x_share_cap, ex.share * 100) + LEAST(r.grow_cap, GREATEST(0, ex.grow) / ex.total * 100) + ex.bonus
         + IF(NOT ex.has_absent, 0,
              IF(ex.ab_cost < GREATEST(r.x_proj_abs, ex.total * r.x_proj_share), IFNULL(ex.absent_bonus, r.x_absent_bonus), r.x_absent_used))
         + IF(ex.hint_n > 0, LEAST(r.x_hint_cap, r.x_hint_per * ex.hint_n), IF(ex.gate_n > 0, LEAST(r.x_hint_cap, r.x_hint_per * ex.gate_n), 0))
         + IF(ex.hook = 'gemini_mix' AND gx.on_ AND gx.tuned, r.g_tune_bonus, 0)
         + LEAST(r.kw_cap, r.kw_per * ex.kw_n) AS raw,
         FALSE AS always
  FROM ex CROSS JOIN r CROSS JOIN gx
  WHERE NOT (ex.rc < IFNULL(ex.requires_min_cost, 0) AND ex.gate_n = 0)
    AND NOT (ex.share < IFNULL(ex.requires_min_share, r.x_share_min) AND NOT ex.flagged AND ex.gate_n = 0)),
al AS (
  SELECT a.* EXCEPT (raw, always), ROUND(IF(a.always, GREATEST(a.raw, r.always_min), a.raw), 1) AS score
  FROM (SELECT * FROM opt UNION ALL SELECT * FROM xp) AS a CROSS JOIN r),
dv AS (
  SELECT al.*, ROW_NUMBER() OVER (PARTITION BY kind, category ORDER BY score DESC, ord) AS cat_rn FROM al),
hd AS (
  SELECT dv.*, IF(kind = 'expand' AND cat_rn = 1,
                  COUNTIF(cat_rn = 1) OVER (PARTITION BY kind ORDER BY score DESC, ord ROWS UNBOUNDED PRECEDING), NULL) AS head_rn
  FROM dv),
rk AS (
  SELECT hd.*, ROW_NUMBER() OVER (PARTITION BY kind ORDER BY IFNULL(head_rn <= r.diversify, FALSE) DESC, score DESC, ord) AS rec_rank
  FROM hd CROSS JOIN r)
SELECT rk.kind, rk.rec_rank, rk.id AS offer_id, rk.title, rk.category, rk.support, rk.techs, rk.signal_names, rk.related_cost,
       CASE WHEN rk.score >= r.high_min
                 AND IFNULL(COUNTIF(rk.score >= r.high_min) OVER (PARTITION BY rk.kind ORDER BY rk.rec_rank ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) < r.high_max
            THEN '높음' WHEN rk.score >= r.mid_min THEN '중간' ELSE '낮음' END AS priority,
       rk.score, rk.hypothesis, rk.questions
FROM rk CROSS JOIN r;

-- p11: 급증·신규·연속 증가 SKU의 증가 원인 추정. 대상 판정은 item_change(임계값: cost_rule), 약정 SKU는 signal 표의 commitments 신호.
-- 전월 비용·사용량이 모두 있으면 증가액 = 사용량 변화분(전월 단가 기준) + 단가 변화분(이번 달 사용량 기준)으로 나누고 큰 쪽을 원인으로 본다. 사업적 원인은 추정하지 않는다.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.sku_cause(p_customer STRING, p_month STRING, p_service STRING)
OPTIONS (description = '기준월에 급증·신규·연속 증가로 판정된 SKU의 증가 원인 추정(cause): 사용량 증가 | 단가 상승 | 신규 사용 | 약정 신규 구매 | 약정 증액·갱신 | 판단 불가. 사용량·단가 변화분은 둘 다 비교할 수 있을 때만 있다.')
AS
WITH u AS (
  SELECT service_name, sku_name, APPROX_TOP_COUNT(usage_unit, 1)[SAFE_OFFSET(0)].value AS usage_unit,
         IFNULL(SUM(IF(invoice_month < PARSE_DATE('%Y-%m', p_month), usage, 0)), 0) AS prev_usage,
         IFNULL(SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), usage, 0)), 0) AS cur_usage
  FROM cost_ontology.cost_scope(p_customer, FORMAT_DATE('%Y-%m', DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH)), p_month, p_service, '', '')
  GROUP BY service_name, sku_name),
x AS (
  SELECT i.service_name, i.item AS sku_name, i.is_surge, i.is_new, i.is_rising, i.prev, i.cur, i.diff, u.usage_unit, u.prev_usage, u.cur_usage,
         c.sku_name IS NOT NULL AS is_commit,
         c.sku_name IS NULL AND i.prev > 0 AND u.prev_usage > 0 AND u.cur_usage > 0 AS can_split
  FROM cost_ontology.item_change(p_customer, p_month, p_service) AS i
  JOIN u ON u.service_name IS NOT DISTINCT FROM i.service_name AND u.sku_name IS NOT DISTINCT FROM i.item
  LEFT JOIN (SELECT service_name, sku_name FROM cost_ontology.signal_match(p_customer, p_month) WHERE signal_id = 'commitments') AS c
    ON c.service_name IS NOT DISTINCT FROM i.service_name AND c.sku_name IS NOT DISTINCT FROM i.item
  WHERE i.level = 'sku' AND (i.is_surge OR i.is_new OR i.is_rising)),
v AS (
  SELECT x.*, IF(can_split, prev * SAFE_DIVIDE(cur_usage - prev_usage, prev_usage), NULL) AS usage_change_cost FROM x)
SELECT service_name, sku_name, CASE WHEN is_surge THEN '급증' WHEN is_new THEN '신규' ELSE '연속 증가' END AS flag,
       prev, cur, diff, usage_unit, prev_usage, cur_usage, usage_change_cost, diff - usage_change_cost AS price_change_cost,
       CASE WHEN is_commit THEN IF(prev <= 0, '약정 신규 구매', '약정 증액·갱신 (사용량 증가 아님)')
            WHEN can_split THEN IF(ABS(usage_change_cost) >= ABS(diff - usage_change_cost), '사용량 증가', '단가 상승')
            WHEN prev <= 0 THEN '신규 사용' ELSE '판단 불가' END AS cause
FROM v;

-- p11: 서비스별 추정 약정 비중. Compute Engine = 약정 ÷ (약정 + 온디맨드 vCPU·메모리), 그 외 = 약정 ÷ 서비스 총비용. SKU 정의는 signal 표(commitments·gce_ondemand).
CREATE OR REPLACE TABLE FUNCTION cost_ontology.commit_ratio(p_customer STRING, p_month STRING)
OPTIONS (description = '기준월 서비스별 약정 비용(전월 포함)과 추정 약정 비중(commit_pct, %). 청구 SKU 기반 추정치로, 실제 약정 사용률·커버리지가 아니다. Compute Engine과 약정 비용이 있는 서비스만.')
AS
WITH c AS (
  SELECT service_name, sku_name,
         SUM(IF(invoice_month = PARSE_DATE('%Y-%m', p_month), cost, 0)) AS cur,
         SUM(IF(invoice_month < PARSE_DATE('%Y-%m', p_month), cost, 0)) AS prev,
         COUNTIF(invoice_month = PARSE_DATE('%Y-%m', p_month)) AS n
  FROM cost_ontology.customer_cost(p_customer)
  WHERE invoice_month BETWEEN DATE_SUB(PARSE_DATE('%Y-%m', p_month), INTERVAL 1 MONTH) AND PARSE_DATE('%Y-%m', p_month)
  GROUP BY service_name, sku_name),
g AS (
  SELECT c.service_name, SUM(c.cur) AS service_cost,
         SUM(IF(m.is_commit, c.cur, 0)) AS commit_cost, SUM(IF(m.is_commit, c.prev, 0)) AS prev_commit_cost,
         IF(c.service_name = 'Compute Engine', SUM(IF(m.is_ondemand, c.cur, 0)), NULL) AS ondemand_cost
  FROM c LEFT JOIN (
    SELECT service_name, sku_name, LOGICAL_OR(signal_id = 'commitments') AS is_commit, LOGICAL_OR(signal_id = 'gce_ondemand') AS is_ondemand
    FROM cost_ontology.signal_match(p_customer, p_month) WHERE signal_id IN ('commitments', 'gce_ondemand') GROUP BY service_name, sku_name) AS m
    ON m.service_name IS NOT DISTINCT FROM c.service_name AND m.sku_name IS NOT DISTINCT FROM c.sku_name
  GROUP BY c.service_name HAVING SUM(c.n) > 0)   -- 기준월 데이터가 없으면 0원이 아니라 0건
SELECT service_name, commit_cost, prev_commit_cost, ondemand_cost, service_cost,
       SAFE_DIVIDE(commit_cost, IF(service_name = 'Compute Engine', commit_cost + ondemand_cost, service_cost)) * 100 AS commit_pct
FROM g WHERE service_name = 'Compute Engine' OR commit_cost != 0;

-- p11: 제안 ↔ 관련 서비스. 제안에 연결된 신호(optimize = 활성 신호, expand = 선행 신호)의 기준월 비용을 서비스별로 나눈다. 같은 (서비스, SKU)는 제안당 한 번만.
CREATE OR REPLACE TABLE FUNCTION cost_ontology.offer_service(p_customer STRING, p_month STRING)
OPTIONS (description = '기준월 지원 제안별 관련 서비스와 비용, 제안 신호 비용 안의 비중(share_pct, %). 내부 전용 열 없음.')
AS
WITH up AS (
  SELECT DISTINCT os.offer_id, m.service_name, m.sku_name
  FROM cost_ontology.offer_signal AS os
  JOIN cost_ontology.signal_hit(p_customer, p_month) AS sh ON sh.signal_id = os.signal_id
  JOIN cost_ontology.signal_match(p_customer, p_month) AS m ON m.signal_id = os.signal_id
  WHERE (os.role = 'signal' AND sh.active) OR os.role = 'requires'),
s AS (
  SELECT up.offer_id, c.service_name, SUM(c.cost) AS cost
  FROM up JOIN cost_ontology.customer_cost(p_customer) AS c
    ON c.service_name IS NOT DISTINCT FROM up.service_name AND c.sku_name IS NOT DISTINCT FROM up.sku_name
  WHERE c.invoice_month = PARSE_DATE('%Y-%m', p_month)
  GROUP BY up.offer_id, c.service_name)
SELECT o.kind, o.rec_rank, o.offer_id, o.title, s.service_name, s.cost,
       SAFE_DIVIDE(s.cost, SUM(s.cost) OVER (PARTITION BY o.offer_id)) * 100 AS share_pct
FROM cost_ontology.offer_hit(p_customer, p_month) AS o JOIN s ON s.offer_id = o.offer_id;
