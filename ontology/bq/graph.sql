-- 비용 온톨로지 BigQuery Graph. 선행: tables.sql. load_billing.ps1이 적재 후 매번 다시 실행한다(재실행 안전).
-- 노드·엣지는 모두 뷰라서 적재 즉시 그래프에 반영된다.
-- ponytail: 매 조회마다 daily_cost를 집계한다. 데이터가 수천만 행을 넘어 느려지면 g_incurred만 테이블로 바꾸고 load_billing.sql에서 갱신.
--
-- (Alias)-[ALIAS_OF]->(Customer)-[OWNS]->(Project)-[INCURRED {invoice_month, usage, cost}]->(Sku)-[BELONGS_TO]->(Service)
-- 용어·규칙·검증된 쿼리는 그래프가 아니라 KC(Knowledge Catalog)에 둔다.

CREATE OR REPLACE VIEW cost_ontology.g_customer
OPTIONS (description = '그래프 노드 Customer: 고객 키와 청구월 범위') AS
SELECT customer, MIN(invoice_month) AS first_month, MAX(invoice_month) AS last_month,
       COUNT(DISTINCT invoice_month) AS n_months
FROM cost_ontology.daily_cost GROUP BY customer;

CREATE OR REPLACE VIEW cost_ontology.g_alias
OPTIONS (description = '그래프 노드 Alias: 고객 이름·별칭(name_key = 소문자, 공백·_·- 제거)') AS
SELECT name_key, ANY_VALUE(name) AS name FROM cost_ontology.customer_name GROUP BY name_key;

CREATE OR REPLACE VIEW cost_ontology.g_project
OPTIONS (description = '그래프 노드 Project: 고객별 GCP 프로젝트') AS
SELECT customer, project_id, ARRAY_AGG(project_name ORDER BY invoice_month DESC LIMIT 1)[OFFSET(0)] AS project_name
FROM cost_ontology.daily_cost GROUP BY customer, project_id;

CREATE OR REPLACE VIEW cost_ontology.g_service
OPTIONS (description = '그래프 노드 Service: GCP 서비스') AS
SELECT DISTINCT service_name FROM cost_ontology.daily_cost;

CREATE OR REPLACE VIEW cost_ontology.g_sku
OPTIONS (description = '그래프 노드 Sku: 서비스 안의 과금 항목(sku_id는 서비스·SKU 이름과 1:1)') AS
SELECT sku_id, ANY_VALUE(sku_name) AS sku_name, ANY_VALUE(service_name) AS service_name, ANY_VALUE(usage_unit) AS usage_unit
FROM cost_ontology.daily_cost GROUP BY sku_id;

CREATE OR REPLACE VIEW cost_ontology.g_alias_of
OPTIONS (description = '그래프 엣지 ALIAS_OF: 별칭 → 고객') AS
SELECT DISTINCT name_key, customer FROM cost_ontology.customer_name;

CREATE OR REPLACE VIEW cost_ontology.g_owns
OPTIONS (description = '그래프 엣지 OWNS: 고객 → 프로젝트') AS
SELECT DISTINCT customer, project_id FROM cost_ontology.daily_cost;

CREATE OR REPLACE VIEW cost_ontology.g_incurred
OPTIONS (description = '그래프 엣지 INCURRED: 프로젝트 → SKU, 청구월별 사용량·비용 합계') AS
SELECT customer, project_id, sku_id, invoice_month, SUM(usage) AS usage, SUM(cost) AS cost
FROM cost_ontology.daily_cost GROUP BY customer, project_id, sku_id, invoice_month;

CREATE OR REPLACE VIEW cost_ontology.g_belongs_to
OPTIONS (description = '그래프 엣지 BELONGS_TO: SKU → 서비스') AS
SELECT sku_id, service_name FROM cost_ontology.g_sku;

CREATE OR REPLACE PROPERTY GRAPH cost_ontology.cost_graph
  NODE TABLES (
    cost_ontology.g_customer AS Customer KEY (customer) LABEL Customer PROPERTIES ALL COLUMNS,
    cost_ontology.g_alias    AS Alias    KEY (name_key) LABEL Alias PROPERTIES ALL COLUMNS,
    cost_ontology.g_project  AS Project  KEY (customer, project_id) LABEL Project PROPERTIES ALL COLUMNS,
    cost_ontology.g_sku      AS Sku      KEY (sku_id) LABEL Sku PROPERTIES ALL COLUMNS,
    cost_ontology.g_service  AS Service  KEY (service_name) LABEL Service PROPERTIES ALL COLUMNS
  )
  EDGE TABLES (
    cost_ontology.g_alias_of AS AliasOf KEY (name_key, customer)
      SOURCE KEY (name_key) REFERENCES Alias (name_key)
      DESTINATION KEY (customer) REFERENCES Customer (customer)
      LABEL ALIAS_OF PROPERTIES ALL COLUMNS,
    cost_ontology.g_owns AS Owns KEY (customer, project_id)
      SOURCE KEY (customer) REFERENCES Customer (customer)
      DESTINATION KEY (customer, project_id) REFERENCES Project (customer, project_id)
      LABEL OWNS PROPERTIES ALL COLUMNS,
    cost_ontology.g_incurred AS Incurred KEY (customer, project_id, sku_id, invoice_month)
      SOURCE KEY (customer, project_id) REFERENCES Project (customer, project_id)
      DESTINATION KEY (sku_id) REFERENCES Sku (sku_id)
      LABEL INCURRED PROPERTIES ALL COLUMNS,
    cost_ontology.g_belongs_to AS BelongsTo KEY (sku_id)
      SOURCE KEY (sku_id) REFERENCES Sku (sku_id)
      DESTINATION KEY (service_name) REFERENCES Service (service_name)
      LABEL BELONGS_TO PROPERTIES ALL COLUMNS
  )
  OPTIONS (description = '비용 온톨로지 그래프: Alias→Customer→Project→Sku→Service, 엣지 INCURRED에 청구월별 비용');
