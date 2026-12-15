# AXISTant Backend (BFF)

Backend ของ AXISTant สำหรับ 1 UC (deploy แยกชุดต่อ UC ตาม BOM v4) ใช้โครงเดิมของ be-ptt-abdul (Quart, chat history ใน Cosmos DB, PIS) แต่เปลี่ยนการตอบคำถามเป็น multi-agent บน Semantic Kernel 1.47 และเรียก Azure ทุก service ด้วย Microsoft Entra ID แทน API key

## ลำดับการทำงาน

| ขั้น | หน้าที่ | ไฟล์ |
|---|---|---|
| L0 Workspace + ACL | หาหน่วยงานของผู้ใช้จาก PIS แล้วเทียบกับ cfg_department, cfg_scope_dept และ user_override ได้รายการ scope ที่ผู้ใช้เห็นใน UC นี้ ถ้าไม่มี scope เลยจะตอบ 403 | `backend/shared/acl.py` |
| L1 Intent + L2 Routing | router model (gpt-6.1-terra) จัดประเภทคำถาม เลือก skill ไม่เกิน 2 ตัว และเขียนคำค้นของแต่ละ skill ถามกลับเฉพาะเมื่อไม่รู้ว่าผู้ใช้ถามเรื่องอะไร ถ้ารู้เรื่องแต่ตีความได้หลายแบบ เช่น ไม่ระบุว่าเป็นปริมาณหรือราคา จะค้นให้ครบทุกแบบแทนการถามกลับ | `backend/uc01_chat/router.py` |
| AG-01 knowledge_qa | gpt-6.1-sol เป็นตัวดึงความรู้ ระบบค้น AI Search ด้วยคำค้นของ router ก่อน (hybrid + semantic ranker ที่ chunk ย่อย กรองด้วย scope ของผู้ใช้ เอกสารที่ active และ knowledge_group ของ skill แล้วใช้หน้าเต็มหรือกลุ่มหัวข้อเป็นหลักฐาน) จากนั้น model อ่านผล ค้นเพิ่มด้วยคำของตัวเองได้ และเลือกเอกสารที่ตอบได้พร้อมบันทึกข้อเท็จจริง | `backend/uc01_chat/knowledge_agent.py`, `knowledge.py` |
| AG-02 analytical_qa | main model เขียน SQL ตรวจว่าเป็น SELECT อย่างเดียว และแก้ SQL ได้ 1 ครั้ง รันที่ Azure SQL พร้อมตัวตนผู้ใช้ใน SESSION_CONTEXT หรือรันด้วย DuckDB กับตาราง Parquet ที่ ingestion ทำจากรายงาน Excel (`ANALYTICAL_BACKEND=tables`) หรือเปลี่ยนไปใช้ Internal MCP (Phase 1 ยังไม่ใช้) | `backend/uc01_chat/analytical.py`, `tables.py` |
| External | เปิดหน้าเว็บเฉพาะเว็บไซต์ใน whitelist ตาม scope ของผู้ใช้ และเรียกเฉพาะ tool ของ MCP server ภายนอกที่อยู่ใน whitelist | `backend/uc01_chat/external.py`, `websites.py` |
| Answer Composer + Citation | ส่วนหนึ่งของ AG-00 ใช้ router model (gpt-6.1-terra) ตาม `COMPOSER_SERVICE` ตอบจากหลักฐานเท่านั้น ใช้บันทึกของ AG-01 ช่วยหาข้อมูล อ้างอิง [docN] พร้อมไฟล์ หน้า ชีต และเซลล์ ถ้าหลักฐานไม่พอให้วางแผนใหม่ 1 ครั้ง แต่ถ้า model เขียนคำตอบไม่สำเร็จจะไม่วางแผนใหม่ | `backend/uc01_chat/composer.py`, `orchestrator.py` |
| L3 Fallback | ตอบส่วนที่หาได้ บอกสิ่งที่ยังขาด และแนะนำให้ระบุเพิ่มหรือติดต่อผู้รับผิดชอบ | `backend/uc01_chat/composer.py` |

รายการ skill และ knowledge_group อยู่ใน `backend/uc01_chat/config/skills.json` เพิ่มหรือแก้ได้โดยไม่ต้องแก้โค้ด ค่า `knowledge_groups` ต้องตรงกับ tag ที่ ingestion ใส่ในเอกสาร skill ใดมี `answer_guidelines` ตัวสรุปคำตอบจะใช้แนวทางนั้นเมื่อ skill นั้นพบหลักฐาน เช่น โครงสรุปมติและการใช้ถ้อยคำผู้ได้รับมอบหมายตามเอกสารของ policy การนำเกณฑ์มาตรฐานบัญชีมาตัดสินข้อเท็จจริงในคำถาม การคำนวณ การสรุปภาพรวมมาตรฐาน และการแยกรายจ่ายตามลักษณะงานของ accounting_standard การขึ้นต้นด้วยบริบทจากหน้าแรกเมื่อสรุปเอกสารทั้งฉบับของ general การระบุหน้าที่ของหน่วยงานให้ครบของ process และการเทียบงวดกับการตอบราคาก่อนปริมาณเมื่อคำถามไม่ระบุของ financial_data skill ใดมี `search_guidelines` ผู้ค้นเอกสาร (AG-01) จะได้แนวทางนั้นต่อท้ายกติกาการค้น เช่น accounting_standard ให้หาเกณฑ์การระบุสัญญาเช่าให้ครบ และเลือกเอกสารสรุปของมาตรฐาน (wrap-up) เมื่อผู้ใช้ขอภาพรวม ส่วน `glossary` คือคำที่ผู้ใช้เขียนต่างจากเอกสาร เช่น เปิดอยู่ หมายถึงสถานะ Active และราคาแหล่งซื้อทุกแหล่ง หมายถึงราคา Pool ตัวสรุปคำตอบใช้ตีความทุกคำถาม แนวทางเหล่านี้มีผลกับทุกคำถามของ skill นั้น หลังแก้จึงควรทดสอบชุดคำถามทั้งชุดซ้ำ ไม่ใช่เฉพาะข้อที่ตั้งใจแก้

คำอธิบายของ financial_data บอก router ว่ามีตารางเรื่องใดบ้าง (ตอนนี้มีข้อมูลซื้อก๊าซกับ FX และรายชื่อพนักงาน GBS) เมื่อ ingestion สร้างตารางของรายงานใหม่ ให้เพิ่มชื่อเรื่องในคำอธิบายนี้ด้วย รายงานที่ยังไม่มีตาราง เช่น รายงานสถานี NGV ของ UC01-22 ตอบผ่าน skill general จากเนื้อหาไฟล์ในคลังความรู้

API ใช้รูปแบบเดิมของ be-ptt-abdul (`/conversation`, `/history/*`) คำตอบอยู่ใน `choices[0].messages` เป็นข้อความ role `tool` ที่มี citations ตามด้วยข้อความ role `assistant` และเพิ่ม field `agent` (intent, skill ที่ใช้, เป็น fallback หรือไม่) frontend เดิมจึงเรียกใช้ได้ทันที

## โครงสร้าง
```
app.py                      app factory: โหลด shared routes + blueprint ของ UC ตาม APP_UC
backend/shared/             ส่วนที่ทุก UC ใช้ร่วมกัน: settings, services (Cosmos, ACL, PIS, LLM), routes (health, history, content), acl, models, llm, fencing, mcp_runner, sql_guard, content, export (ไฟล์ Word และ Excel), activity (กิจกรรมล่าสุด), auth/, history/, tasks/ (งานตั้งเวลา), config/dev_acl.json
backend/uc01_chat/          UC01 Chat: routes (/conversation, /history/generate, /attachments), attachments (อ่านไฟล์แนบ), orchestrator, router, composer, skills, knowledge, knowledge_agent, analytical, external, websites, config/
backend/uc02_report/        UC02 Report (ยังไม่มีโค้ด)
backend/uc03_validator/     UC03 Validator (ยังไม่มีโค้ด)
APP_UC                      env เลือก UC ที่รัน (ค่าเริ่มต้น uc01_chat)
devui/index.html            หน้าทดสอบที่ /dev (เฉพาะ non-prod)
infra/search/idx-uc01.json  นิยาม AI Search index
scripts/                    เครื่องมือ: websites_from_xlsx.py (whitelist เว็บไซต์), qa_eval/ (ทดสอบถามตอบจากไฟล์ Q&A ทั้งหน้าเว็บและ command line)
tests/shared/, tests/uc01_chat/  unit test (ไม่ต้องต่อ Azure)
CICD/DOCKER/Dockerfile      image สำหรับ App Service (Python 3.13)
```

## การตั้งค่า

คัดลอก `.env.example` เป็น `.env` แล้วแก้ค่า บน Azure ให้ตั้งเป็น environment variable ของ app และอ้างค่าลับจาก Key Vault

### ค่าลับใน Key Vault

ทุก service ของ Azure ใช้ Microsoft Entra ID จึงไม่มี key ของ Cosmos, AI Search, Storage หรือ SQL ให้เก็บ ค่าลับที่มีได้มีเพียงเท่านี้ (ชื่อใน Key Vault ใช้ได้แค่ตัวอักษร ตัวเลข และ `-`)

| Secret ใน Key Vault | Environment variable | ใช้เมื่อ |
|---|---|---|
| `azure-openai-api-key` | `AZURE_OPENAI_API_KEY` | เลือกใช้ key กับ Foundry แทน Entra ID (ไม่บังคับ) |
| `pis-client-secret` | `PIS_CLIENT_SECRET` | เมื่อเปิดใช้ PIS |
| `jwt-secret` | `JWT_SECRET` | เมื่อใช้ `AUTH_MODE=jwt` เท่านั้น |
| `content-link-secret` | `CONTENT_LINK_SECRET` | เมื่อเปิดไฟล์อ้างอิงด้วย ONLYOFFICE (ค่าสุ่มยาวอย่างน้อย 32 ตัวอักษร) |
| `onlyoffice-jwt-secret` | `ONLYOFFICE_JWT_SECRET` | เมื่อเปิดไฟล์อ้างอิงด้วย ONLYOFFICE (ค่าเดียวกับ JWT secret ของ Document Server) |

บน Container Apps ให้สร้าง secret แบบอ้าง Key Vault ด้วย managed identity ของ app แล้วตั้ง environment variable เป็น `secretref:<ชื่อ secret>` identity ต้องได้ role Key Vault Secrets User

Managed identity ของ UC (เช่น id-axistant-uc1-prod) ต้องได้สิทธิ์ดังนี้

| Service | สิทธิ์ |
|---|---|
| Foundry / Azure OpenAI | Cognitive Services OpenAI User บน deployment ของ UC |
| AI Search | Search Index Data Reader บน index ของ UC |
| Cosmos DB | Cosmos DB Built-in Data Contributor ที่ scope /dbs/db-ucNN และ Built-in Data Reader ที่ /dbs/db-app |
| Blob Storage | Storage Blob Data Reader บน container docs-ucN |
| Azure SQL | `CREATE USER [id-axistant-ucN-prod] FROM EXTERNAL PROVIDER;` แล้วให้ role db_datareader เท่านั้น |
| APIM (MCP) | ตาม validate-jwt ของ product ของ UC กำหนด token_scope ใน MCP_SERVERS |

### การยืนยันตัวตน

BOM v4 ให้หน้า UI ของ UC (app-axistant-ucN-fe) เป็นตัว login ผ่าน App Service Authentication ส่วน BFF เป็น private และรับ JWT ค่าเริ่มต้นจึงเป็น `AUTH_MODE=entra` หน้า UI ต้องขอ access token ของ BFF (scope ของ app registration ของ BFF) แล้วส่งมาใน `Authorization: Bearer` ระบบตรวจลายเซ็นกับ key ของ tenant ตรวจ audience กับ `ENTRA_AUDIENCES` และ issuer กับ `ENTRA_TENANT_ID` จากนั้นใช้ claim `oid` เป็น user id และ `preferred_username` เป็นอีเมลสำหรับถาม PIS

โหมดอื่นคือ `easyauth` (เปิด App Service Authentication บน BFF เองและอ่าน header X-MS-CLIENT-PRINCIPAL) `jwt` (Access_Token HS256 แบบ be-ptt-abdul) และ `none` สำหรับเครื่อง dev เท่านั้น ระบบไม่ยอมให้ใช้ `none` เมื่อ `APP_ENV=prod`

ระหว่างที่ยังไม่มี PIS ทุก env ที่ไม่ใช่ prod จะถือว่าผู้ใช้ทุกคนอยู่หน่วยงานตาม `DEV_DEPARTMENT_CODE` ส่วน prod ที่ไม่มี PIS จะไม่รู้หน่วยงาน ผู้ใช้จะเข้าได้เฉพาะ scope ที่ให้ไว้ใน user_override (ใช้ `oid` ของผู้ใช้เป็น user_id)

หน้า UI ที่อยู่คนละโดเมนกับ backend และเรียก API จากเบราว์เซอร์โดยตรง ต้องตั้ง `CORS_ORIGINS` เป็นรายการ origin คั่นด้วยจุลภาค หรือ `*` สำหรับทุก origin ระบบไม่อนุญาต credentials เพราะ token ส่งใน header ไม่ใช่ cookie และเปิดให้อ่าน header `Content-Disposition` เพื่อเอาชื่อไฟล์ของ `/content` ถ้าเว้นว่างจะไม่ส่ง CORS header เลย บน be-axistant (dev) ตั้งเป็น `*` ไว้ก่อน ควรจำกัดเป็น URL จริงของหน้า UI ก่อนขึ้น prod

### Cosmos DB

| Database | Container | Partition key | เก็บ |
|---|---|---|---|
| `COSMOS_DATABASE` (เช่น db-uc01) | `COSMOS_CONVERSATIONS_CONTAINER` (เช่น conversations) | `/conversation_id` หรือ `/userId` | ประวัติแชทและงานตั้งเวลาของ UC |
| `COSMOS_CONFIG_DATABASE` (เช่น db-app) | `COSMOS_CONFIG_CONTAINER` (เช่น config) | อะไรก็ได้ เช่น `/config_id` | ตาราง ACL ที่ใช้ร่วมกันทุก UC |

ต้องสร้าง database และ container ไว้ก่อน เพราะ role ฝั่ง data สร้าง container เองไม่ได้ ถ้าไม่ตั้ง `COSMOS_CONFIG_DATABASE` ระบบใช้ database เดียวกับประวัติแชท

ระบบอ่าน partition key ของ container ประวัติแชทเองตอนเริ่มใช้งาน ทุกเอกสารมีทั้ง `userId` และ `conversation_id` และทุกครั้งที่อ่านหรือลบจะตรวจว่าเป็นของผู้ใช้คนนั้น ส่วน container config ระบบค้นข้ามทุก partition โดยกรองด้วย field `type` จึงไม่ขึ้นกับค่า `config_id` แนะนำให้ใส่ `config_id` เท่ากับ `type`

### ตาราง ACL

เอกสารใน container config แต่ละแบบมีหน้าตาดังนี้

```json
{ "id": "dept-บบญ", "config_id": "department", "type": "department", "dept_code": "บบญ", "code_prefix": "2010", "is_active": true }
{ "id": "UC-02-9|บบญ", "config_id": "scope_dept", "type": "scope_dept", "scope_code": "UC-02-9", "uc_code": "UC-02", "dept_code": "บบญ", "default_role_code": "PREPARER" }
{ "id": "ovr-001", "config_id": "user_override", "type": "user_override", "user_id": "<user id>", "scope_code": "UC-02-3", "role_code": "VIEWER", "expires_at": "2027-03-31T00:00:00Z" }
```

ทดสอบในเครื่องโดยไม่ต่อ Cosmos ได้ด้วย `ACL_STATIC_CONFIG_PATH=backend/shared/config/dev_acl.json`

### AI Search index

นิยาม index อยู่ที่ `infra/search/idx-uc01.json` (เปลี่ยน `name` ตาม UC) ใช้ analyzer ภาษาไทย `th.microsoft` กับ title และ content มี semantic configuration ชื่อ `default` และ vector ขนาด 3072 มิติสำหรับ text-embedding-3-large ถ้าใช้ embedding model อื่นต้องแก้ `dimensions` ให้ตรงก่อนสร้าง เพราะแก้ภายหลังไม่ได้

| Field | ใช้ทำอะไร |
|---|---|
| id | key ของ chunk ใช้ได้เฉพาะ a-z, A-Z, 0-9, `_`, `-`, `=` (ถ้าสร้างจาก path ให้ encode ก่อน) |
| document_id | รหัสไฟล์ ทุก chunk ของไฟล์เดียวกันมีค่าเดียวกัน |
| parent_id | id ของ parent ของ child (ว่างใน parent และ block) |
| is_parent, chunk_type | parent ของหน้า (`parent`) หรือของกลุ่มหัวข้อ (`topic_group`) เป็น true ส่วน `child` และ `block` เป็น false |
| chunk_no | ลำดับ chunk ในไฟล์ |
| title, content, vector | ข้อความและ embedding สำหรับค้นหา parent ไม่มี vector |
| context_header | หัวข้อของหน้า ("หัวข้อหลัก > หัวข้อย่อย") หรือชื่อกลุ่มหัวข้อ |
| filepath, url, page, page_end, sheet, cell | ตำแหน่งสำหรับ citation และ `/content` กลุ่มหัวข้อมีหน้าแรกใน page และหน้าสุดท้ายใน page_end |
| knowledge_group | กลุ่มความรู้ ต้องตรงกับ `knowledge_groups` ใน skills.json (policy, accounting_standard, tax, solution, process, general) |
| share_uc, share_with | สิทธิ์: รหัส UC และ scope เช่น UC-01-1 หรือ All (ไฟล์ใน common-kb เป็น All ผู้ใช้ทุกคนของ UC เห็น) |
| owner_department | หน่วยงานเจ้าของ (โฟลเดอร์แรกของ path) เอกสารที่ไม่ได้แชร์ All (department-kb) ผู้ใช้เห็นเฉพาะเมื่อ scope ตรงและอยู่หน่วยงานเดียวกัน เพราะสองหน่วยงานมีโฟลเดอร์ scope เลขเดียวกันได้ เช่น บญญ และ บรญ มี UC01-1 ปิดได้ด้วย `SEARCH_FIELD_OWNER_DEPARTMENT=` |
| document_type, version, effective_date, last_modified | tag จาก ingestion ไว้กรองและแสดงผล |
| document_status | เอกสารที่ใช้ตอบต้องเป็น `active` |

สร้างด้วย portal (Indexes, Add index, Add index (JSON)) หรือ `az rest` โดยผู้สร้างต้องได้ role Search Service Contributor

```
az rest --method put --resource https://search.azure.com --headers "Content-Type=application/json" --url "https://<search-service>.search.windows.net/indexes/idx-uc01?api-version=2024-07-01" --body @infra/search/idx-uc01.json
```

index ที่สร้างไว้ก่อนมี parent-child เพิ่ม field ได้โดยไม่ต้องสร้างใหม่ ใช้คำสั่งเดียวกัน (PUT ทั้งนิยาม field เดิมต้องเหมือนเดิม) แล้วนำเข้าเอกสารใหม่ ingestion จะลบ chunk แบบเดิมของไฟล์นั้นให้เอง

ชื่อ field ตั้งได้ใน `SEARCH_FIELD_*` ถ้า index ยังไม่มี field สิทธิ์ให้ตั้ง `SEARCH_ACL_ENABLED=false` ชั่วคราว (ผู้ใช้จะเห็นทุกเอกสารใน index ของ UC)

### Parent-child

โครงเดียวกับ RAG ของ QSHE ingestion (`axistant_ingest` ใน be-ptt-qshe-data-prep) แบ่ง PDF และไฟล์ Office ที่แปลงเป็น PDF ดังนี้

- parent 1 ตัวต่อหน้า เก็บข้อความทั้งหน้า ไม่มี vector และไม่ถูกค้นตรง
- child ตัดจากหน้าละ 500 ตัวอักษร (overlap 50) ขึ้นต้นด้วยสรุปเอกสาร 1 ประโยค และ "หัวข้อ: <หัวข้อของหน้า> | หน้า: N" เป็นตัวที่ถูกค้น
- topic_group รวมหน้าติดกันที่หัวข้อหลักเดียวกันเป็น parent อีกตัว child ของกลุ่มแทน child ของหน้าเหล่านั้น
- block คือตารางจาก Excel และข้อความที่ไม่มีหน้า ถูกค้นและใช้ตอบตามที่เป็น

ตอนตอบ knowledge skill ค้นเฉพาะ `is_parent ne true` (เอกสารแบบเดิมที่ไม่มี field นี้ยังค้นเจอ) รวม child ที่อยู่ใต้ parent เดียวกัน ดึง parent ด้วยเงื่อนไขสิทธิ์ชุดเดิม เพิ่มหน้าถัดไปของไฟล์เดียวกัน `SEARCH_EXPAND_PAGES` หน้า (ค่าเริ่มต้น 2 ตาม QSHE) ตัดหน้าที่อยู่ในกลุ่มหัวข้อที่ได้มาแล้ว และเรียงตามลำดับไฟล์ที่พบก่อนแล้วตามเลขหน้า ได้ไม่เกิน `SEARCH_MAX_PARENTS` ชิ้นต่อ skill ถ้าดึง parent ไม่ได้จะใช้ child แทน หลักฐานแต่ละชิ้นส่งให้ model ไม่เกิน `ANSWER_EVIDENCE_MAX_CHARS` ตัวอักษร ปิด parent-child ได้ด้วย `SEARCH_PARENT_CHILD=false`

ต่างจาก QSHE ตรงที่เชื่อม child กับ parent ด้วย `parent_id` แทนการค้นด้วย sourcepage และ parent ไม่มี vector แทน zero vector

### รายงานหลายงวด

รายงานชุดเดียวกันที่เก็บไว้หลายงวด เช่น `202512.xlsx`, `202605.xlsx` และ `202610.xlsx` ของ UC01-22 มีเนื้อหาเกือบเหมือนกัน และงวดหลังมักมีข้อมูลย้อนหลังของงวดก่อนอยู่แล้ว search จึงจัดอันดับไฟล์เหล่านี้แบบไม่มีลำดับที่ใช้ได้ และใน index ไม่มีวันที่ให้เรียง ระบบจึงอ่านงวดจากชื่อไฟล์ (`backend/uc01_chat/periods.py`) ในรูป 202610, 2026-10, Oct26, ต.ค. 69 หรือ พฤศจิกายน 2568 ไฟล์ในโฟลเดอร์เดียวกันที่ชื่อเหมือนกันยกเว้นงวดถือเป็นรายงานชุดเดียวกัน

- ผลค้นของรายงานชุดเดียวกันอยู่ติดกัน ณ ตำแหน่งที่พบรายงานชุดนั้นครั้งแรก ถ้าคำค้นไม่ระบุงวด เรียงงวดล่าสุดก่อน ถ้าระบุงวด (รวมงวดสะสมแบบ 4M/26) เรียงรายงานของงวดล่าสุดที่ถามก่อน ตามด้วยงวดก่อนหน้า แล้วจึงงวดหลังจากนั้น
- AG-01 เห็นงวดในผลค้น (`period`) และ composer เห็น "งวดตามชื่อไฟล์" ในหัวของหลักฐาน
- คำถามที่ไม่ระบุงวด หรือถามถึงปัจจุบันหรือล่าสุด ตอบจากรายงานงวดล่าสุดพร้อมบอกงวด ไม่ถือว่าขาดข้อมูลปัจจุบัน ถ้าคำถามระบุงวด ใช้รายงานของงวดนั้น ถ้าเทียบหลายงวด ใช้รายงานของงวดล่าสุดที่ถามก่อน

### Model ของแต่ละหน้าที่ และ AG-01 knowledge agent

AG-00 ใช้ gpt-6.1-terra ทั้งหมด คือวางแผน วางแผนใหม่ และเขียนคำตอบ (`COMPOSER_SERVICE=router`) ส่วน AG-01 ใช้ gpt-6.1-sol เป็นตัวดึงความรู้ (`KNOWLEDGE_AGENT_SERVICE=main`) agent เว็บไซต์และ MCP ยังใช้ gpt-6.1-terra ตาม `TOOL_SERVICE` ขั้นตอนของ AG-01 ต่อ 1 skill มีดังนี้

1. ระบบค้นด้วยคำค้นที่ router เขียน ได้ผลค้นแรก (seed) แบบเดียวกับการค้นปกติ
2. ส่ง seed ให้ gpt-6.1-sol ผ่าน Responses API ในรูปผลของ tool `search_documents` ครั้งแรก พร้อมคำถามของผู้ใช้และคำค้น model ค้นเพิ่มด้วยคำของตัวเองได้ไม่เกิน `KNOWLEDGE_AGENT_MAX_SEARCHES` ครั้ง ทุกครั้งใช้เงื่อนไขสิทธิ์ที่ระบบสร้างจากผู้ใช้และ skill model กำหนดได้แค่คำค้น
3. model ตอบรหัสเอกสารที่ตอบได้ (selected) ความครอบคลุม (coverage) บันทึกข้อเท็จจริง (notes) และสิ่งที่ยังไม่พบ ระบบแปลงรหัสกลับเป็นเอกสารจาก index ตามตัวอักษร composer จึงอ้างอิงได้เฉพาะข้อความจาก index เอกสารที่ส่งให้ composer มีไม่เกิน `SEARCH_MAX_PARENTS` ชิ้น เรียงลำดับความสำคัญเป็นผลค้นแรกที่คะแนนสูงสุด (`KNOWLEDGE_AGENT_KEEP_SEED_TOP`) เอกสารที่ notes อ้างถึง แล้วจึงเอกสารที่เลือก ถ้าคำค้นขอสรุปเอกสารทั้งฉบับ model ต้องเลือกหน้าแรกหรือหน้าปกที่บอกชื่อเรื่อง การประชุม หรือวันที่ด้วย และถ้าขอภาพรวมหรือ Concept Map ของมาตรฐาน model ค้นเพิ่มแยกตามหัวข้อหลักที่ผลค้นแรกยังไม่มี
4. notes เขียนบรรทัดละหนึ่งเรื่องพร้อมรหัสเอกสารในวงเล็บเหลี่ยม เช่น `[@1]` หรือ `[@1, @3]` (ไม่ใช้รูป K1 เพราะซ้ำกับที่อยู่เซลล์ของ Excel และ @ นอกวงเล็บเหลี่ยมถือเป็นข้อความธรรมดา เช่น ราคา @25 บาท) ระบบตัดบรรทัดที่ไม่มีรหัส อ้างรหัสที่ไม่มีจริง หรืออ้างเอกสารที่ไม่ได้ส่งให้ composer ออก จึงไม่มีข้อความใดใน notes ที่ไม่มีเอกสารรองรับ notes ใช้ช่วยหาข้อมูลเท่านั้น ไม่ใช่แหล่งอ้างอิง

ทุก call ส่ง `store=False` จึงไม่มีอะไรเก็บไว้ที่ model service ถ้า model ช้าเกิน `KNOWLEDGE_AGENT_TIMEOUT_SECONDS` (นับจากเริ่ม skill และหยุดก่อน `SKILL_TIMEOUT_SECONDS` 5 วินาทีเสมอ) ตอบผิดรูปแบบ หรือ API error ระบบใช้ผลค้นแรกแทนเหมือนการค้นปกติ โดยไม่ retry ซ้ำ ถ้า model service ล้มเหลวติดกัน `KNOWLEDGE_AGENT_BREAKER_FAILURES` ครั้ง (429, 5xx, เชื่อมต่อไม่ได้ หรือหมดเวลา ส่วนคำตอบผิดรูปแบบไม่นับ) จะพัก agent ไว้ `KNOWLEDGE_AGENT_BREAKER_SECONDS` วินาที แล้วให้คำขอเดียวลองเรียก model ก่อน ถ้าสำเร็จจึงเปิดใช้ตามปกติ ปิด agent ได้ด้วย `KNOWLEDGE_AGENT_ENABLED=false` และกลับไปให้ gpt-6.1-sol เขียนคำตอบได้ด้วย `COMPOSER_SERVICE=main`

ถ้า model ของ composer เรียกไม่สำเร็จ (เช่น 429 หรือ content filter) ระบบไม่วางแผนใหม่ ถ้ารอบก่อนหน้ามีคำตอบบางส่วนพร้อมแหล่งอ้างอิงจะตอบด้วยคำตอบนั้น ถ้าไม่มีจะตอบให้ผู้ใช้ลองถามใหม่ ถ้า router เรียกไม่สำเร็จตอนวางแผนใหม่ ระบบหยุดและใช้คำตอบของแผนเดิม (trace มี `composer_failed` และ `replan_failed`) ข้อความในเอกสาร บันทึก และคำถามที่ดูเหมือน tag ของ prompt เช่น `</evidence>` หรือป้าย `[doc2]` รวมถึงรูปที่ซ่อนด้วยอักขระมองไม่เห็นหรือตัวอักษรหน้าตาคล้ายกัน จะถูกเขียนเป็นข้อความธรรมดาก่อนส่งให้ model สิ่งที่ยังไม่พบและแผนเดิมส่งให้ router ในข้อความของผู้ใช้แบบมีขอบเขต ไม่ใส่ใน system prompt และคำถามกลับที่ router เขียนตอนวางแผนใหม่จะไม่แสดงถ้ามีลิงก์ อีเมล หรือขอรหัสผ่านหรือ OTP field `model` ของ API บอก deployment ที่เขียนคำตอบตาม `COMPOSER_SERVICE` ซึ่งใช้กับการทักทายด้วย

log บรรทัด `answer` มี trace ของ agent คือรหัสเอกสารที่ได้ ที่เลือก และที่ถูกตัด coverage เวลาและจำนวน token ของแต่ละ step โดยไม่มีเนื้อหาเอกสาร คำค้นที่ model เขียนเองบันทึกเป็น hash (sha256 12 ตัวแรก) และความยาว ไม่บันทึกข้อความ

ผลทดสอบกับ index dev (ธ.ค. 2569) คำถามที่ตอบได้ในรอบเดียวใช้เวลา 8 ถึง 12 วินาที คำถามที่ต้องวางแผนใหม่ใช้ 23 ถึง 46 วินาที เช่น หาไม่พบ ข้อมูลขัดกัน หรือ router เลือก skill เว็บไซต์ซึ่งยังอ่านหน้าเว็บใน dev ไม่ได้ ลดเวลาได้ด้วย `KNOWLEDGE_AGENT_MAX_SEARCHES=1` หรือ `MAX_REPLANS=0`

### เว็บไซต์ภายนอก

skill ของ agent external เปิดหน้าเว็บได้เฉพาะเว็บไซต์ใน `EXTERNAL_WEBSITES_PATH` (JSON) แต่ละเว็บไซต์มี scope_code ผู้ใช้เห็นเฉพาะเว็บไซต์ของ scope ตัวเองและของ All สร้างไฟล์จาก external_website.xlsx ได้ด้วย

```
.venv\Scripts\python scripts\websites_from_xlsx.py "..\Vendor\บญญ\UC01\UC01-6\Input\Masterdata\external_website.xlsx"
```

URL ที่เปิดได้ต้องเป็น host เดียวกับเว็บไซต์ใน whitelist (www กับไม่มี www ถือเป็นเว็บเดียวกัน แต่ sub-domain อื่นไม่ได้) เป็น http หรือ https พอร์ต 80 หรือ 443 และไม่มี user/password ใน URL ทุก redirect ถูกตรวจซ้ำ ไม่ส่ง cookie หรือ token และเปิดได้ไม่เกิน `EXTERNAL_MAX_FETCHES` หน้าต่อคำถาม (ค่าเริ่มต้น 8) agent ได้รับคำสั่งให้เปิดเฉพาะหน้ารายการข่าวที่เกี่ยวกับคำถามและเหลือจำนวนครั้งอย่างน้อยครึ่งหนึ่งไว้เปิดตัวข่าว ค่านี้ต้องมากกว่าจำนวนเว็บไซต์ของ scope เสมอ ไม่เช่นนั้น agent จะเปิดได้แค่หน้ารายการ ลิงก์ที่ชี้ไป URL เดียวกันหลายครั้ง เช่น ป้ายหมวด หัวข่าว และอ่านต่อ ใช้ข้อความที่ยาวที่สุดเป็นชื่อลิงก์ model จึงแยกข่าวแต่ละเรื่องได้ ระบบอ่าน HTML ที่ server ส่งมาเท่านั้น ไม่รัน JavaScript หน้าที่โหลดรายการด้วย JavaScript จึงไม่เห็นรายการ แต่ถ้าเว็บมี RSS หรือ Atom ระบบอ่านได้ ลิงก์ feed ในหน้า ทั้ง `<link rel="alternate">` ลิงก์ที่เป็นไอคอน และลิงก์ที่เปิดด้วย script (`data-link`) จะอยู่ต้นรายการลิงก์ชื่อ "RSS" เมื่อเปิด feed จะได้รายการข่าวล่าสุดไม่เกิน 20 ข่าว แต่ละข่าวมีวันที่ หัวข่าว ย่อหน้าแรก และลิงก์ ส่วน feed ความเห็นของ WordPress ถูกตัดออก ถ้าหน้าข่าวมีสรุปใน meta description ที่ไม่อยู่ในเนื้อหน้า ระบบใส่สรุปนั้นไว้ต้นข้อความด้วย เว็บใน whitelist ของ UC-01-6 ที่อ่านได้จากเครือข่าย Metro มีห้าเว็บ คือ สนพ. จากหน้ารายการ กกพ. ผ่าน RSS และเว็บข่าวฐานเศรษฐกิจ ไทยพับลิก้า กับกรุงเทพธุรกิจ ซึ่งเพิ่มตามข่าวที่ไฟล์ Q&A ใช้และเปิดได้ทั้งหน้ารายการและตัวข่าว ถ้าคำถามมีลิงก์ข่าวของเว็บใน whitelist agent จะเปิดลิงก์นั้นโดยตรง เว็บรัฐบาลไทยโหลดข่าวจาก `/api/` ซึ่ง robots.txt ห้ามบอตไว้และไม่มี RSS ส่วนศูนย์ข่าวพลังงานตอบ HTTP 403 จากระบบตรวจบอตของ Cloudflare ทุกหน้า บน Azure App Service (Southeast Asia) ผลต่างออกไป เมื่อตรวจด้วย curl จาก Kudu ของ app วันที่ 11 ธ.ค. 2569 หน้าเว็บของกรุงเทพธุรกิจและไทยพับลิก้าตอบ HTTP 403 จาก Cloudflare challenge (robots.txt และ feed ของไทยพับลิก้ายังเปิดได้) และเชื่อมต่อ www.erc.or.th ไม่ได้ภายใน 15 วินาที จึงเหลือ สนพ. กับฐานเศรษฐกิจที่เปิดได้ ผลทดสอบ Q&A ที่รันจากเครื่องในเครือข่าย Metro จึงไม่สะท้อนการเปิดเว็บบน Azure วันที่ 15 ธ.ค. 2569 เว็บรัฐบาลไทยก็ตอบ HTTP 403 จาก Cloudflare challenge ทุกหน้าเมื่อเรียกจาก Azure เช่นกัน เว็บที่ปฏิเสธเหล่านี้ระบบค้นซ้ำด้วย Web Search ตามย่อหน้าถัดไป

เว็บใน whitelist ที่ปฏิเสธการเข้าถึงจาก server ของเรา (HTTP 401, 403, 407, 429, 5xx หรือเชื่อมต่อไม่ได้ ส่วน 404 ถือว่า URL ผิด ไม่นับ) ระบบค้นซ้ำด้วย Web Search ของ Foundry (`backend/uc01_chat/web_search.py`) ผ่าน Responses API ของ deployment ตาม `TOOL_SERVICE` ฝั่ง Microsoft (Bing) เป็นผู้ค้นและเปิดหน้า IP ขาออกของ Azure จึงไม่มีผล การค้นจำกัดเฉพาะโดเมนของเว็บที่ปฏิเสธด้วย `allowed_domains` และเก็บเฉพาะผลที่ source เป็นหน้าของเว็บเหล่านั้นและเป็นหน้าที่ Web Search เปิดหรืออ้างอิงจริง ลิงก์ markdown ในเนื้อหาถูกตัดออกก่อนส่งให้ composer Web Search เริ่มเมื่อเวลาของ skill เหลืออย่างน้อย 15 วินาที และหยุดก่อน `SKILL_TIMEOUT_SECONDS` 3 วินาที ถ้าค้นไม่ทันหรือล้มเหลว ผลจากเว็บที่เปิดได้ยังอยู่ครบ ทดสอบวันที่ 15 ธ.ค. 2569 คำถามข่าว ครม. 8 ธ.ค. 2569 ได้ข้อมูลจากหน้า thaigov.go.th/th/news/172140 และ PDF สรุปมติใน 12 ถึง 27 วินาที ใช้ token ขาเข้าราว 36,000 ถึง 46,000 ต่อครั้งและมีค่า Web Search แยกจากค่า model ข้อจำกัดคือ Web Search ค้นได้อย่างเดียว เปิด URL ที่ให้มาตรง ๆ ไม่ได้ คำถามที่มีแต่ลิงก์จึงอาจไม่ได้ผล และคำค้นถูกส่งไป Bing ซึ่งอยู่นอก compliance boundary ของ Azure (ไม่ส่งตัวตนผู้ใช้หรือข้อมูลภายใน) ปิดได้ด้วย `EXTERNAL_WEB_SEARCH=false`

ไฟล์แนบ PDF และ Word (.docx) เปิดด้วย `fetch_page` ได้เหมือนหน้าเว็บ ตัวอ่านอยู่ใน `backend/uc01_chat/documents.py` ใช้ standard library กับ defusedxml เท่านั้น อ่าน PDF ที่สร้างจากโปรแกรม (Word, LibreOffice และเครื่องมือออกรายงานส่วนใหญ่) รวมฟอนต์ไทยที่มี ToUnicode และแก้สระอำที่ Word กับ TH SarabunPSK เขียนเป็นช่องว่าง ตัดเลขหน้าและหัวกระดาษที่ทำเครื่องหมาย artifact ออก ส่วน Word อ่านย่อหน้าและตารางตามลำดับ ไฟล์สแกนที่เป็นภาพ PDF ที่เข้ารหัส และไฟล์ .doc แบบเก่าอ่านไม่ได้ ระบบตอบข้อความแจ้งเหตุให้ model แทน ไฟล์ใหญ่ได้ไม่เกิน 10 MB และข้อความที่ส่งให้ model ถูกตัดที่ `EXTERNAL_PAGE_MAX_CHARS` เหมือนหน้าเว็บ ถ้าไฟล์ยาวกว่านั้นผลจะมี `note` บอกว่าได้เฉพาะช่วงต้น ชื่อผลเป็นชื่อไฟล์กับจำนวนหน้า เช่น `ft.pdf (PDF 2 หน้า)` หน้าเว็บมักลิงก์ไฟล์ไว้นอก `<a>` เช่น pdf.js ใน iframe ของ กกพ. หรือปุ่มดาวน์โหลดของเว็บรัฐบาลไทยที่ URL อยู่ในข้อมูลของ script ระบบจึงหา URL ไฟล์ .pdf และ .docx ใน HTML ดิบของเว็บเดียวกันด้วย แล้วใส่ไว้ต่อจากลิงก์ RSS ชื่อ "ไฟล์แนบ PDF: <ชื่อไฟล์>" ไม่เกิน 5 ไฟล์ ลิงก์ไฟล์ที่ชื่อไม่บอกชนิด เช่น "ดาวน์โหลด" จะต่อท้ายด้วย "(PDF)" ทดสอบกับข่าวจริงแล้ว PDF ข่าว กกพ. 2 หน้าอ่านใน 0.3 วินาที และ PDF สรุปข่าวการประชุม ครม. 42 หน้าของเว็บรัฐบาลไทยอ่านใน 0.5 วินาที แต่ agent ยังไปไม่ถึงหน้าข่าวของเว็บรัฐบาลไทยเอง เพราะหน้ารายการไม่มีลิงก์ข่าว

agent ที่เรียก tool (เว็บไซต์ และ MCP) ใช้ model ตาม `TOOL_SERVICE` ค่าเริ่มต้นคือ router (gpt-6.1-terra) กับ `TOOL_REASONING_EFFORT=none` เพราะ gpt-6.1-sol เรียก function tool ผ่าน chat completions ไม่ได้

skill ที่เป็น fallback (general) ค้นทุก knowledge_group ที่ผู้ใช้มีสิทธิ์ เพื่อให้หาเอกสารเจอแม้ router เลือก skill ไม่ตรง

### เปิดไฟล์อ้างอิง

`GET /content/<filepath>` เปิดไฟล์ที่อ้างอิงในคำตอบจาก container ของ UC (`CONTENT_CONTAINER` เช่น docs-uc1 ใน staxistant ของแต่ละ env) โดย `<filepath>` คือค่า filepath ของ citation ก่อนส่งไฟล์ระบบค้น index ของ UC ด้วยเงื่อนไขสิทธิ์ชุดเดียวกับตอนค้นคำตอบ (UC, scope และเอกสาร active) บวก `filepath eq '<filepath>'` ถ้าไม่พบ chunk ใดเลยจะตอบ 404 ทั้งกรณีไม่มีไฟล์และไม่มีสิทธิ์ เพื่อไม่บอกว่าไฟล์มีอยู่จริง

เงื่อนไขที่ต้องตกลงกับ ingestion

- field filepath ใน index ต้องเป็น filterable
- ค่า filepath ต้องเป็นชื่อ blob ใน container หรือมีส่วนหน้าที่ตัดออกได้ด้วย `CONTENT_PATH_PREFIX` และไม่ควรขึ้นต้นด้วย `/`
- ทุก chunk ของไฟล์เดียวกันควรมี share_uc และ share_with เหมือนกัน

PDF, รูปภาพ และไฟล์ข้อความจะเปิดในเบราว์เซอร์ ไฟล์ชนิดอื่นจะถูกดาวน์โหลด route นี้ต้องมี token เหมือน route อื่น หน้า UI จึงต้องเรียกผ่าน server ของ UI ที่แนบ Bearer token ให้ ไม่ใช่เปิดลิงก์ตรงจากเบราว์เซอร์ Managed identity ของ UC ต้องได้ role Storage Blob Data Reader บน container ของ UC

`POST /content` ใช้รูปแบบเดียวกับ backend เดิม หน้า UI ส่ง `{"citation": "<filepath>"}` พร้อม token แล้วได้ `{"data": "<ลิงก์>", "url", "expires", "title", "content_type"}` ระบบตรวจสิทธิ์แบบเดียวกับ `GET /content/<filepath>` แล้วให้ลิงก์ SAS แบบอ่านอย่างเดียวไปที่ไฟล์นั้นใน Blob storage โดยตรง หน้า UI ใส่ลิงก์ใน iframe หรือ img ได้โดยไม่ต้องแนบ token ลิงก์หมดอายุตาม `CONTENT_LINK_SECONDS` (300 วินาที) และกำหนดชนิดไฟล์ให้ PDF รูปภาพ และข้อความเปิดในเบราว์เซอร์ ไฟล์อื่นดาวน์โหลด storage account ปิด shared key ลิงก์จึงลงนามด้วย user delegation key ของ identity ของ app ซึ่งต้องมี role Storage Blob Data Reader ขึ้นไปที่ระดับ storage account (role ระดับ container ขอ key ไม่ได้ ระบบจะตอบ 503) ระบบขอ key ครั้งละประมาณหนึ่งชั่วโมงแล้วใช้ซ้ำ ผู้ที่ได้ลิงก์ไปเปิดไฟล์ได้จนกว่าลิงก์หมดอายุ

### ไฟล์แนบในแชต

ผู้ใช้แนบไฟล์กับคำถามได้ หน้า UI อัปโหลดทีละไฟล์ด้วย `POST /attachments` (multipart/form-data ช่อง `file`) ได้ id กลับมา แล้วส่ง id ใน `attachments` ของ `/history/generate` หรือ `/conversation` ไม่เกิน `ATTACHMENT_MAX_PER_MESSAGE` (5) ไฟล์ต่อคำถาม ถ้าส่งไฟล์โดยไม่พิมพ์คำถาม ระบบถามว่า "สรุปไฟล์ที่แนบ"

- ชนิดไฟล์: PDF ที่มีข้อความ Word (.docx) Excel (.xlsx, .xlsm) CSV และไฟล์ข้อความ (.txt, .md) อ่านด้วย standard library และ defusedxml เท่านั้น PDF และ Word ใช้ตัวอ่านเดียวกับไฟล์แนบของเว็บไซต์ภายนอก (`documents.py`) Excel อ่านค่าที่คำนวณไว้ของสูตร แปลงวันที่ตามรูปแบบของเซลล์ ข้ามชีตที่ซ่อน และทำเป็นตาราง Markdown ต่อชีต ไฟล์ CSV และข้อความรับ UTF-8 และ Windows-874 ส่วน PDF ที่เป็นภาพสแกน รูปภาพ .doc และ .xls ยังอ่านไม่ได้ ระบบตอบข้อความแจ้งเหตุ
- การเก็บ: เก็บเฉพาะข้อความของไฟล์ (ไม่เก็บตัวไฟล์) ใน Cosmos DB เดียวกับประวัติแชท เป็น item ชนิด `attachment` แบ่งเป็นส่วน คือหน้าของ PDF ชีตของ Excel (ชีตยาวแบ่งตามแถวและมีหัวตารางทุกส่วน) หรือช่วงละประมาณ 3,000 ตัวอักษร ไฟล์ใหญ่ได้ไม่เกิน `ATTACHMENT_MAX_BYTES` (10 MB) ข้อความเก็บได้ไม่เกิน `ATTACHMENT_MAX_CHARS` (200,000 ตัวอักษร เพราะ item ของ Cosmos ใหญ่ได้ไม่เกิน 2 MB) เปิด ใช้ และลบได้เฉพาะผู้ที่อัปโหลด
- การตอบ: ไฟล์ผูกกับบทสนทนาที่ใช้ครั้งแรก ทุกคำถามถัดไปในบทสนทนานั้นอ่านไฟล์ให้เองโดยไม่ต้องส่ง id ซ้ำ ส่วนของไฟล์เป็นหลักฐานชนิด `attachment` ก่อนหลักฐานจาก skill คำตอบจึงอ้าง [docN] พร้อมหน้าหรือชีตได้เหมือนเอกสารในคลัง ถ้าไฟล์ทั้งหมดยาวเกิน `ATTACHMENT_CONTEXT_CHARS` (40,000 ตัวอักษร) ระบบส่งหน้าแรกของแต่ละไฟล์กับส่วนที่มีคำใกล้คำถามมากที่สุด และบอก model ว่าส่งมาเฉพาะหน้าใด router ได้รู้ชื่อไฟล์แนบ และตอบ `files_only` มาด้วยเฉพาะเมื่อบทสนทนามีไฟล์แนบ ถ้าคำถามตอบได้จากไฟล์อย่างเดียว (เช่น "สรุปไฟล์นี้" หรือถามค่าในไฟล์) ระบบตอบจากไฟล์โดยไม่ค้นคลังและไม่เรียก skill (trace มี `files_only`) ถ้า model เห็นว่าข้อมูลในไฟล์ไม่พอ การวางแผนใหม่ยังเลือก skill ไปค้นต่อได้ ถ้าคำถามต้องเทียบกับระเบียบหรือใช้ข้อมูลนอกไฟล์ ระบบค้นคลังตามปกติแล้วส่งทั้งสองอย่างให้ model
- การลบ: ไฟล์ถูกลบพร้อมบทสนทนา (`/history/delete`, `/history/delete_all`, `/history/clear`) ไฟล์ที่อัปโหลดแล้วไม่ได้ใช้ในแชทที่บันทึกภายใน `ATTACHMENT_ORPHAN_HOURS` (24 ชั่วโมง) ถูกลบตอนผู้ใช้คนนั้นอัปโหลดไฟล์ถัดไป `DELETE /attachments/<id>` ลบไฟล์เดียว คำถามในประวัติยังแสดงชื่อไฟล์ (`attachments` ของข้อความใน `/history/read`) แต่คำถามถัดไปจะไม่อ่านไฟล์นั้น
- citation ของไฟล์แนบมี `source_type` เป็น `attachment` `title` เป็นชื่อไฟล์ และไม่มี `filepath` หน้า UI จึงแสดงข้อความที่อ้างแทนการเปิดไฟล์

### สร้างไฟล์จากแชต

ผู้ใช้ขอให้แชตทำผลลัพธ์เป็นไฟล์ Word Excel หรือ PowerPoint ได้ เช่น "ร่างบันทึกสรุปเกณฑ์ค่าใช้จ่ายค้างจ่ายเป็น Word" "ทำรายการตรวจก่อนปิดงวดเป็น Excel" หรือ "ทำสไลด์สรุปขั้นตอนปิดงวด" รวมถึงขอให้ทำคำตอบก่อนหน้าเป็นไฟล์

- การรับคำขอ: router ตอบ `file` (docx, xlsx, pptx หรือ none) มากับแผนทุกครั้ง ไฟล์ที่ผู้ใช้แนบมาไม่นับเป็นคำขอไฟล์ และการขอสรุปเอกสารนำเสนอที่มีอยู่ในคลังก็ไม่นับ หน้า UI ส่ง `file` (docx, xlsx หรือ pptx รับ word, excel, ppt และ powerpoint ด้วย) ใน `/history/generate` หรือ `/conversation` แทนได้ และค่าที่ส่งมามีผลก่อนที่ router เห็น ค่าอื่นได้ 400 โดยยังไม่บันทึกอะไร คำขอไฟล์ที่ router มองเป็นคุยเล่นจะถูกวางแผนเป็นคำถามทั่วไป เพราะไฟล์ต้องมีเนื้อหา
- การเขียน: composer ได้กติกาเพิ่มให้เขียนคำตอบเป็นเนื้อไฟล์ บรรทัดแรกเป็นชื่อเรื่อง (`# ...`) ไม่มีประโยคเกริ่นแบบแชต Word แบ่งด้วยหัวข้อ Excel ใส่ข้อมูลหลักเป็นตาราง Markdown ที่มีหน่วยในหัวคอลัมน์ PowerPoint ใช้หนึ่งหัวข้อ `##` ต่อหนึ่งสไลด์ หัวข้อละไม่เกิน 6 ประเด็นสั้น ๆ ทุกแบบห้ามใส่อีโมจิหรือสัญลักษณ์ตกแต่ง ยังต้องอ้าง [docN] และตอบจากหลักฐานเหมือนเดิม
- ผลลัพธ์: response มี `file` คือ `format` และ `name` (ตั้งจากชื่อเรื่อง หรือจากคำถาม) `/history/generate` ให้ `url` ของ `GET /history/export` ด้วย และเก็บ `file` ไว้กับข้อความคำตอบ (`/history/read` คืนให้) ระบบเก็บคำตอบเป็นข้อความและสร้างไฟล์ตอนดาวน์โหลด จึงไม่ต้องใช้ Blob คำตอบที่ข้อมูลไม่ครบ (fallback) ได้ไฟล์ด้วยถ้ามีส่วนที่อ้างอิงหลักฐานได้ ไฟล์มีข้อความ "ข้อมูลที่ยังไม่พบ" แต่ไม่มีประโยคแนะนำให้ถามใหม่ซึ่งมีไว้สำหรับแชต ถ้าไม่พบข้อมูลเลยจะไม่มี `file` ส่วน `/conversation` ไม่บันทึกคำตอบ จึงได้ `file` ที่ไม่มี url
- ไฟล์: `GET /history/export` ของคำตอบที่มี `file` ใช้ชื่อเรื่องเป็นชื่อเอกสาร ไม่ใส่คำถามและวันที่ตอบ ตั้งชื่อไฟล์ตาม `file.name` และใช้รูปแบบที่ขอไว้ถ้าไม่ส่ง `format` (ส่ง `format` เพื่อเอาอีกรูปแบบได้) รูปแบบไฟล์เหมือนการส่งออกของงานตั้งเวลา

### ประวัติแชทและข้อมูลผู้ใช้

`GET /history/list` รับ `kind` (chat หรือ task) `pinned` (true หรือ false) `q` (ค้นในชื่อบทสนทนา ไม่สนตัวพิมพ์เล็กใหญ่) `limit` (1 ถึง 100 ค่าเริ่มต้น 25) และ `offset` body เป็นรายการเหมือนเดิม ส่วนจำนวนทั้งหมดของทุกหน้าอยู่ใน header `X-Total-Count` (เปิดให้ JavaScript ข้ามโดเมนอ่านได้ทาง CORS แล้ว) sidebar จึงขอ `pinned=true` สำหรับส่วนปักหมุด และ `pinned=false` สำหรับส่วนล่าสุด

`POST /history/pin` ส่ง `{"conversation_id": ..., "pinned": true|false}` เพื่อปักหมุดหรือเลิกปักหมุด บทสนทนาที่ปักหมุดมี `pinned: true` และ `pinnedAt` การปักหมุดไม่เปลี่ยน `updatedAt` บทสนทนาจึงอยู่ที่เดิมเมื่อเรียงตามวันที่

`GET /me` ให้ชื่อ อีเมล หน่วยงาน scope และบทบาทของผู้ใช้ใน UC นี้ สำหรับเมนูบัญชีและหน้าตั้งค่า `has_access` เป็น false เมื่อหน่วยงานไม่มี scope ใน UC นี้ และ `features` บอกว่า backend เปิดประวัติแชทและงานตั้งเวลาหรือไม่ หน้าเว็บจึงซ่อนเมนูที่ใช้ไม่ได้

### กิจกรรมล่าสุด

`GET /activity/recent?days=7&q=&limit=50` ให้รายการ "กิจกรรมล่าสุด" ของหน้าแรก ในรูปแบบเดียวกับต้นแบบหน้าแรก (`id, uc, title {th, en}, user, ref, at, status, href`) เพิ่ม `type` id ที่ใช้เปิด (`conversation_id`, `task_id`, `run_id`) และข้อความไทย `at_text` กับ `status_text` ข้อมูลมาจาก Cosmos DB ของประวัติแชท ได้แก่ แชทที่ผู้ใช้ถาม (หนึ่งรายการต่อบทสนทนา) รอบของงานตั้งเวลา (สำเร็จเป็น success ไม่สำเร็จเป็น review ผู้ทำเป็น "ระบบ" เว้นแต่สั่งรันเอง) และการเปลี่ยนแปลงงานตั้งเวลา (general) ค้นด้วย `q` ได้ทั้งชื่อกิจกรรม รหัสอ้างอิง และชื่อผู้ใช้ หน้าแรกที่รวมหลาย UC เรียก API นี้ของแต่ละ backend แล้วเรียงรวมด้วย `at` หน้า `/dev` แสดงตัวอย่างไว้ใต้คำถามตัวอย่างตอนยังไม่เปิดแชท

### งานตั้งเวลา

ผู้ใช้บันทึกคำสั่งงาน (เช่น "สรุปมติภาครัฐและข่าวที่เกี่ยวข้องกับค่าไฟฟ้าและก๊าซในช่วง 7 วันที่ผ่านมา และแจ้งถ้าไม่มีข่าวใหม่") พร้อมรอบเวลา แล้วระบบถามคำสั่งงานนั้นแทนผู้ใช้ทุกรอบ API อยู่ที่ `/tasks` (ดูใน `/docs` หมวดงานตั้งเวลา) ใช้ได้เมื่อตั้งค่าประวัติแชทใน Cosmos DB แล้ว

- รอบเวลา: รายวัน รายสัปดาห์ (เลือกวัน) ทุก N วัน รายเดือน (วันที่ 1 ถึง 31 หรือวันสุดท้าย) และรายไตรมาส (เดือน ม.ค. เม.ย. ก.ค. ต.ค.) เวลาเป็น Asia/Bangkok ค่าเริ่มต้นคือทุกวันจันทร์ 08:00 น. ตาม D-05 ตัวเลือกข้ามวันหยุดเลื่อนรอบที่ตรงเสาร์ อาทิตย์ หรือวันใน `TASK_HOLIDAYS_PATH` (ไฟล์ JSON รายการวันที่ `YYYY-MM-DD`) ไปวันทำการถัดไป ยังไม่มีไฟล์วันหยุดของ ธปท. จึงข้ามเฉพาะเสาร์อาทิตย์
- การทำงานแต่ละรอบ: ระบบหาหน่วยงานและสิทธิ์ของผู้สร้างใหม่ทุกรอบ ถามผ่าน orchestrator เดียวกับแชต (คำถามมีวันที่ของรอบต่อท้าย เพราะ model ไม่รู้วันที่เอง) แล้วเก็บคำตอบในรอบงานและส่งเข้าแชตของผู้สร้างในบทสนทนา "งานตั้งเวลา: ชื่องาน" ถ้าผู้สร้างไม่มีสิทธิ์แล้ว รอบนั้นไม่สำเร็จด้วยเหตุผล `forbidden`
- แยกใน sidebar: หนึ่งงานมีหนึ่งบทสนทนา แต่ละรอบเพิ่มคำถาม (คำสั่งงานพร้อมวันเวลาของรอบ) และคำตอบหนึ่งคู่ เปิดด้วย `POST /history/read` ได้เหมือนแชทปกติ บทสนทนานี้มี `task_id` หน้า UI จึงขอ `GET /history/list?kind=chat` สำหรับแชทปกติ และ `GET /tasks` สำหรับรายการงาน (`chat_conversation_id` ของแต่ละงานคือบทสนทนาที่จะเปิด) ส่วน `GET /history/list?kind=task` ใช้หาบทสนทนาของงานที่ลบไปแล้ว บทสนทนาที่สร้างก่อนมี `task_id` จะได้ช่องนี้ตอนรันรอบถัดไป ระหว่างนั้นให้ซ่อนบทสนทนาที่ตรงกับ `chat_conversation_id` ของงานออกจากแชทปกติ `GET /tasks/<id>` ให้ `next_runs` คือรอบถัดไป 3 รอบนับจาก `next_run_at` (รอบที่ข้ามแล้วจึงไม่อยู่ในรายการ และว่างเมื่องานพักอยู่) หน้า `/dev` มีตัวอย่างครบ ทั้งรายการงาน ฟอร์มสร้างและแก้ไขงานพร้อมดูรอบถัดไป ปุ่มรันตอนนี้ พัก ข้ามรอบ ลบ และปุ่ม Export รายงานของงาน
- ขอบเขตเอกสาร: `all` ทั้งคลังตามสิทธิ์ `selected` กรอง AI Search ด้วย filepath ที่เลือก (ซ้อนกับ ACL) `changed` บอกช่วงวันที่ในคำถาม เพราะ index ไม่มีวันที่แก้ไขเอกสารให้กรอง ช่วงยาวหนึ่งรอบของความถี่ (เช่น 7 วันสำหรับรายสัปดาห์ ตาม D-05) และย้อนไปถึงรอบที่สำเร็จล่าสุดถ้านานกว่านั้น
- รูปแบบผลลัพธ์และรายงาน: ผู้ใช้เลือกตอนสร้างงาน (`output`) ได้ 4 แบบ คือข้อความในแชต (`chat` ค่าเริ่มต้น) Word, Excel และ PowerPoint (`powerpoint`) คำตอบทุกรอบอยู่ในแชตเสมอ ส่วนรายงานเป็น Excel เมื่อเลือก Excel เป็น PowerPoint เมื่อเลือก PowerPoint นอกนั้นเป็น Word งาน Excel ขอให้คำตอบสรุปรายการเป็นตาราง และงาน PowerPoint ขอให้แบ่งคำตอบเป็นหัวข้อสั้น ๆ เพื่อทำสไลด์ ปุ่ม Export ของงานเรียก `GET /tasks/<id>/export` (ลิงก์อยู่ใน `export.url` ของงาน) ได้ไฟล์เดียวที่รวมคำตอบทุกรอบที่สำเร็จ เรียงจากรอบแรกไปรอบล่าสุด แต่ละรอบมีหัวข้อวันเวลา ช่วงข้อมูล คำตอบ และแหล่งอ้างอิงของรอบนั้น Excel แยกตารางเป็นชีต "รอบ N ตาราง M" และรวมแหล่งอ้างอิงไว้ชีตเดียวพร้อมคอลัมน์รอบ PowerPoint มีสไลด์หัวของแต่ละรอบ ตามด้วยสไลด์คำตอบและสไลด์แหล่งอ้างอิงของรอบนั้น
- ส่งออก: `GET /tasks/<id>/runs/<run_id>/export?format=docx|xlsx|pptx` และคำตอบใดก็ได้ในแชตด้วย `GET /history/export?conversation_id=...&message_id=...&format=docx|xlsx|pptx` ไฟล์สร้างจาก Office Open XML โดยตรง (ไม่ต้องติดตั้ง library) Word มีรายละเอียดงาน คำตอบ และตารางแหล่งอ้างอิง ตารางกว้างเท่าหน้ากระดาษและกำหนดความกว้างคอลัมน์ตายตัวตามเนื้อหา (คอลัมน์ตัวเลขแคบ คอลัมน์ข้อความได้ที่ที่เหลือ) ข้อความยาวและ URL จึงตัดบรรทัดในช่องแทนการล้นขอบขวา Excel มีชีตผลลัพธ์ ชีตต่อหนึ่งตารางในคำตอบ (ตัวเลขเป็นตัวเลข) และชีตแหล่งอ้างอิง ทุกชีตพิมพ์แนวนอนพอดีความกว้างหนึ่งหน้า PowerPoint (`backend/shared/export_pptx.py`) เป็นสไลด์ 16:9 มีสไลด์ชื่อเรื่องพร้อมรายละเอียด แบ่งคำตอบเป็นสไลด์ตามหัวข้อระดับบนสุด ข้อความหรือตารางที่ยาวเกินต่อไปยังสไลด์ "(ต่อ)" โดยตารางมีหัวตารางซ้ำ และมีสไลด์แหล่งอ้างอิงท้ายสุด Author และ Last Modified By เป็น `EXPORT_AUTHOR` (Metro Systems)
- การตั้งเวลา: ทุก worker ตรวจงานที่ถึงรอบทุก `SCHEDULER_INTERVAL_SECONDS` (60 วินาที) และจองรอบด้วย ETag ของ Cosmos งานจึงไม่ทำซ้ำแม้มีหลาย worker หรือหลาย instance งานที่พลาดหลายรอบทำครั้งเดียวแล้วนัดรอบถัดไปหลังเวลาปัจจุบัน
- App Service plan F1 ไม่มี Always On app จะหยุดเมื่อไม่มีการใช้งานราว 20 นาที และงานจะเริ่มเมื่อมีคนเรียก app ครั้งถัดไป ถ้าต้องการให้ตรงเวลา ต้องเปิด Always On (plan Basic ขึ้นไป) หรือตั้ง `SCHEDULER_TICK_KEY` แล้วให้ตัวตั้งเวลาภายนอก เช่น Logic App หรือ Azure Function แบบ timer เรียก `POST /tasks/tick` พร้อม header `X-Scheduler-Key` ทุก 5 ถึง 15 นาที
- ข้อจำกัด: ผู้ใช้เห็นเฉพาะงานของตัวเอง (ยังไม่มีการแชร์ให้ทั้งหน่วยงาน) สร้างได้ไม่เกิน `TASK_MAX_PER_USER` (20) งานต่อคน หนึ่งรอบใช้เวลาได้ไม่เกิน `TASK_RUN_TIMEOUT_SECONDS` (300 วินาที) งานที่ลบเก็บไว้ `TASK_RETENTION_DAYS` (90 วัน) แล้วลบถาวร การแจ้งเตือนอ่านจาก `GET /tasks/notifications` (ยังไม่ส่งอีเมลหรือ Teams)

### เปิดไฟล์อ้างอิงด้วย ONLYOFFICE

ไฟล์ Excel และ CSV ใน index เก็บเนื้อหาเป็นตาราง Markdown แต่ไฟล์ที่เปิดจาก citation คือไฟล์ต้นฉบับ ONLYOFFICE Document Server ดาวน์โหลดไฟล์เองจาก server และแนบ token ของผู้ใช้ไม่ได้ จึงใช้สองขั้นตอน

1. หน้า UI เรียก `GET /content-viewer/<filepath>` พร้อม token ระบบตรวจสิทธิ์แบบเดียวกับ `/content` แล้วคืนลิงก์ `/content-link/<filepath>?expires=...&signature=...` ที่ลงนามด้วย `CONTENT_LINK_SECRET` ผูกกับไฟล์นั้นและหมดอายุใน `CONTENT_LINK_SECONDS` (300 วินาที)
2. ถ้าตั้ง `ONLYOFFICE_JWT_SECRET` และไฟล์เป็นตาราง เอกสาร หรือสไลด์ คำตอบมี `onlyoffice_config` ที่ลงนามแล้ว (mode view) หน้า UI โหลด `<onlyoffice_url>/web-apps/apps/api/documents/api.js` แล้วส่ง config นี้ให้ `new DocsAPI.DocEditor(...)` ได้ทันที secret ของ Document Server ไม่ต้องอยู่ใน server ของ UI

`key` ของเอกสารคำนวณจาก filepath, etag และเวลาแก้ไขของ blob จึงเปลี่ยนเมื่อไฟล์ถูกแทนที่ `CONTENT_LINK_BASE_URL` ต้องเป็นที่อยู่ของ app ที่ Document Server เข้าถึงได้ เช่น `http://host.docker.internal:50505` เมื่อรัน Document Server ใน Docker บนเครื่อง ถ้าใช้ `AUTH_MODE=easyauth` ต้องยกเว้น path `/content-link/*` ใน auth ของ App Service เพราะ Document Server ไม่มี session ของผู้ใช้ PDF และรูปภาพเปิดจาก `/content` ในเบราว์เซอร์ได้ตามเดิม (`document_type` เป็น null) ไฟล์ .xlsm และ .xls ส่งให้ Document Server เปิดตรง ถ้า Document Server รุ่นที่ใช้เปิดไม่ได้ต้องแปลงเป็น .xlsx ด้วย ConvertService ก่อน

### Azure SQL และ Row-Level Security

ก่อนรัน SQL ทุกครั้ง backend ตั้ง SESSION_CONTEXT 4 ค่าแบบ read-only คือ `user_id`, `department`, `uc_code` และ `scopes` (scope คั่นด้วย comma) ให้ฐานข้อมูลใช้ค่าเหล่านี้กรองแถว ตัวอย่าง (ควรทดสอบกับฐานข้อมูลจริงก่อนใช้)

```sql
CREATE FUNCTION sec.fn_scope_filter(@share_with nvarchar(50))
RETURNS TABLE WITH SCHEMABINDING AS
RETURN SELECT 1 AS allowed
WHERE @share_with = N'All'
   OR @share_with IN (SELECT value FROM STRING_SPLIT(CAST(SESSION_CONTEXT(N'scopes') AS nvarchar(4000)), ','));
GO
CREATE SECURITY POLICY sec.scope_policy
ADD FILTER PREDICATE sec.fn_scope_filter(share_with) ON dbo.example_fact
WITH (STATE = ON);
```

`dbo.example_fact` และคอลัมน์ `share_with` เป็นชื่อสมมติ ให้เปลี่ยนเป็นตารางจริงที่มีคอลัมน์ scope

ใส่เอกสาร schema และความสัมพันธ์ของตาราง (Markdown) ไว้ที่ `SQL_SCHEMA_DOC_PATH` เพื่อให้ model เขียน SQL ได้แม่นขึ้น ถ้าไม่ใส่ ระบบอ่านชื่อตารางและคอลัมน์จาก INFORMATION_SCHEMA ของ schema ใน `SQL_ALLOWED_SCHEMAS`

### ตารางตัวเลขจากรายงาน Excel (`ANALYTICAL_BACKEND=tables`)

คำถามที่ต้องเทียบ จัดอันดับ หรือรวมตัวเลขหลายแหล่งหรือหลายเดือน ตอบจาก chunk ของ search ได้ไม่ดี ingestion (`python -m axistant_ingest.tables` ใน be-ptt-qshe-data-prep) จึงแปลงรายงานที่รู้รูปแบบเป็นตาราง Parquet วางไว้ข้างไฟล์รายงานใน processed store ด้วย path เดียวกับไฟล์ต้นทาง ตอนนี้รองรับ 2 รูปแบบ คือไฟล์วิเคราะห์ FX ซื้อก๊าซของ UC01-8 ซึ่งได้ 2 ตาราง และรายชื่อพนักงาน GBS ของ UC01-6 ซึ่งได้ตาราง `gbs_employees` หนึ่งแถวต่อพนักงานหนึ่งคนในรายชื่อแต่ละวัน พร้อมชื่อฝ่ายและส่วนจาก Index GBS Department ตารางนี้ไม่เก็บรหัสพนักงาน อีเมล และเบอร์โทรศัพท์ และนับจากรายชื่อเอง ไม่ใช้ชีตสรุปในไฟล์

```
บบญ/UC01/UC01-8/Input/common-kb/202604.xlsx.tables/fx_purchase_monthly.parquet
บบญ/UC01/UC01-8/Input/common-kb/202604.xlsx.tables/fx_purchase_summary.parquet
บผญ/UC01/UC01-6/Input/common-kb/202609.xlsx.tables/gbs_employees.parquet
```

backend อ่านไฟล์ `*.tables/*.parquet` จาก container ของ `CONTENT_CONTAINER` (หรือจาก `TABLES_LOCAL_DIR` เมื่อทดสอบบนเครื่อง) เก็บสำเนาไว้ที่ `TABLES_CACHE_DIR` และดึงใหม่เมื่อ ETag เปลี่ยน รายชื่อไฟล์อ่านใหม่ทุก `TABLES_REFRESH_SECONDS` ทุกคำถามสร้างฐานข้อมูล DuckDB ในหน่วยความจำ โหลดเฉพาะไฟล์ที่ผู้ใช้เห็นตามกติกาเดียวกับ index คือรายงานใน common-kb ทุกคนเห็น รายงานในกลุ่มอื่นต้องมี scope ตรง (โฟลเดอร์ที่ 3 ของ path เช่น UC01-8 คือ UC-01-8) และอยู่หน่วยงานเจ้าของ (โฟลเดอร์แรก) ตารางที่ผู้ใช้ไม่มีไฟล์จะว่างแต่ยังมีอยู่ จากนั้นปิดการอ่านไฟล์และล็อกการตั้งค่าก่อนรัน SQL ของ model จำนวนแถวและเวลาใช้ `SQL_MAX_ROWS` และ `SQL_TIMEOUT_SECONDS` เหมือน Azure SQL คำอธิบายตาราง หน่วย และกติกาเลือกรายงานงวดอยู่ใน `backend/uc01_chat/config/tables_schema.md` (`TABLES_SCHEMA_DOC_PATH`) การอ้างอิงชี้ไปที่ไฟล์ Excel ต้นทางเมื่อผลลัพธ์มาจากรายงานเดียว จึงเปิดดูได้เหมือนเอกสารอื่น router เห็น skill ของ analytical (เช่น `financial_data`) เฉพาะเมื่อผู้ใช้มีตารางใน scope ของตน ผู้ใช้ scope อื่นจึงยังได้คำตอบจากเอกสารตามเดิม

ตัวเขียน SQL (ทั้ง Azure SQL และ DuckDB) ได้ทั้งคำค้นที่ router เขียนให้ skill และคำถามเต็มของผู้ใช้ และยึดความหมายของคำถามเมื่อสองอย่างต่างกัน ตัวเขียนใช้ gpt-6.1-sol ซึ่งนับ token ของการคิดรวมด้วย จึงมี `SQL_WRITER_MAX_TOKENS` (ค่าเริ่มต้น 8000) แยกจาก `MAIN_MAX_TOKENS` เพราะ 2000 token ทำให้ SQL ที่ซับซ้อนได้คำตอบว่าง

### MCP

`MCP_SERVERS` เป็น JSON list แต่ละ server ระบุ `kind` (internal หรือ external) และ `allowed_tools` ระบบเปิดให้ model ใช้เฉพาะ tool ที่อยู่ในรายการ ถ้าไม่ระบุจะไม่เปิด tool ใดเลย ชื่อ tool ต้องตรงกับชื่อที่ Semantic Kernel ใช้ (ชื่อ tool ของ MCP server หลังแปลงอักขระที่ใช้ไม่ได้) server แบบ internal จะได้ header X-User-Id, X-User-Department และ X-User-Scopes ส่วน server ภายนอกไม่ได้รับข้อมูลผู้ใช้

## รันและทดสอบ

ต้องใช้ Python 3.13 ขึ้นไป

```
start.cmd
```

สคริปต์สร้าง `.venv` และติดตั้ง dependency ให้เอง บน Linux/macOS ใช้ `./start.sh` ระบบเปิดที่ http://127.0.0.1:50505 ตอนรันในเครื่องให้ `az login` ก่อน เพื่อให้ DefaultAzureCredential ใช้สิทธิ์ของผู้พัฒนาเรียก Azure (ถ้าเพิ่งติดตั้ง Azure CLI ให้เปิด terminal ใหม่เพื่อให้ PATH มีคำสั่ง az)

ถ้าเครือข่ายมี proxy ที่ตรวจ TLS (เช่น certificate ออกโดย proxy ของบริษัท) Python 3.13 ขึ้นไปจะปฏิเสธ certificate ที่ไม่มี Authority Key Identifier และขึ้น error `Missing Authority Key Identifier` ให้ตั้ง `USE_SYSTEM_TRUSTSTORE=true` ระบบจะตรวจ certificate ผ่าน certificate store ของ Windows แทน ใช้เฉพาะในเครื่องผู้พัฒนา ไม่ต้องตั้งบน Azure

```
.venv\Scripts\python -m pytest
```

unit test ไม่เรียก Azure จริง ใช้ model, search และ SQL จำลองทั้งหมด

### หน้าทดสอบ

ตั้ง `DEV_UI_ENABLED=true` แล้วเปิด http://127.0.0.1:50505/dev เป็นหน้าเดียว (`devui/index.html`) ที่เรียก API ของ backend ตัวเดียวกัน ใช้ทดสอบได้ดังนี้

- ถามตอบผ่าน `/history/generate` หรือ `/conversation` (ถ้า backend ไม่ได้ตั้งค่าประวัติแชท)
- ดู intent, skill, fallback และเวลาที่ใช้ของแต่ละคำตอบ
- กดเลขอ้างอิงเพื่อดูแหล่งข้อมูล เนื้อหาที่ใช้ตอบ และเปิดไฟล์ผ่าน `/content` ไฟล์ตาราง เอกสาร และสไลด์มีปุ่มเปิดด้วย ONLYOFFICE ผ่าน `/content-viewer` (ต้องตั้งค่าตามหัวข้อเปิดไฟล์อ้างอิงด้วย ONLYOFFICE)
- ให้ feedback และเปิด/ลบประวัติแชท ปักหมุดหรือเลิกปักหมุด (`POST /history/pin`) และค้นหาบทสนทนาพร้อมจำนวนทั้งหมด (`GET /history/list?q=`)
- ดูชื่อ หน่วยงาน และบทบาทของผู้ใช้จาก `GET /me` ใต้สถานะการเชื่อมต่อ
- แนบไฟล์กับคำถามด้วยปุ่มแนบไฟล์ข้างช่องพิมพ์ (`POST /attachments`) ชื่อไฟล์แสดงใต้คำถาม และแหล่งอ้างอิงจากไฟล์แสดงเป็น "ไฟล์แนบ" พร้อมหน้าหรือชีต
- ขอคำตอบเป็นไฟล์ด้วยตัวเลือกข้างช่องพิมพ์ (ตอบในแชต, ไฟล์ Word, ไฟล์ Excel, ไฟล์ PowerPoint) หรือพิมพ์ในคำถาม คำตอบที่เป็นไฟล์มีการ์ดชื่อไฟล์และปุ่มดาวน์โหลด
- ดูกิจกรรมล่าสุด (`GET /activity/recent`) ค้นหา เลือก 7 หรือ 30 วัน และกดรายการเพื่อเปิดแชทหรืองานตั้งเวลานั้น

ถ้า backend ใช้ `AUTH_MODE=entra` หรือ `jwt` ให้เลือกวิธีส่งตัวตนและวาง token ในช่องด้านซ้าย หน้านี้เปิดได้เฉพาะเมื่อ `APP_ENV` ไม่ใช่ prod และ Dockerfile ไม่ได้คัดลอกโฟลเดอร์ `devui` เข้า image

ส่วนมุมมองผู้ใช้ในหน้านี้ใช้ทดสอบในนามหน่วยงานอื่น หรือจำกัดให้เห็น scope เดียว เช่น บญญ เฉพาะ UC-01-6 หน้าเว็บส่ง header `X-Dev-Department` (code_prefix ของหน่วยงาน เช่น `2020`) และ `X-Dev-Scope` ไปกับทุก request รายการให้เลือกมาจาก `/dev/access` ส่วนตัวตนของผู้ใช้ยังต้องผ่านการยืนยันตามปกติ ประวัติแชทจึงเป็นของผู้ใช้คนเดิม การเปลี่ยนมุมมองจะเริ่มแชทใหม่ backend อ่าน header ทั้งสองเฉพาะเมื่อเปิดหน้าทดสอบและ `APP_ENV` ไม่ใช่ prod ผู้ที่มี token จึงเปิดเอกสาร department-kb ของทุกหน่วยงานได้ใน env ที่เปิดหน้านี้

### เอกสาร API (Swagger)

`docs/openapi.yaml` เป็นเอกสาร OpenAPI 3.0 ของทุก API ใน backend นี้ (method, path, การยืนยันตัวตน, request, response และ error) เปิดใน Swagger Editor หรือ import เข้า Postman ได้ เมื่อตั้ง `DEV_UI_ENABLED=true` ระบบเปิด http://127.0.0.1:50505/docs เป็นหน้า Swagger UI ที่อ่าน `/openapi.yaml` และลองเรียก API ได้จากหน้านั้น (ถ้าใช้ `AUTH_MODE=entra` หรือ `jwt` กด Authorize แล้ววาง token) หน้านี้โหลด Swagger UI จาก cdn.jsdelivr.net และมีเงื่อนไขเดียวกับหน้าทดสอบ คือปิดเมื่อ `APP_ENV` เป็น prod และ image ไม่มีโฟลเดอร์ `devui` กับ `docs` เมื่อเพิ่มหรือแก้ route ให้แก้ `docs/openapi.yaml` ด้วย test จะตรวจว่าทุก route อยู่ในเอกสาร

Docker build จาก root ของโปรเจกต์

```
docker build -f CICD/DOCKER/Dockerfile -t axistant-bff .
```

### ทดสอบถามตอบจากไฟล์ Q&A

`scripts/qa_eval/qa_eval.py` ถามคำถามในไฟล์ Q&A ของผู้ใช้ผ่าน `/conversation` ให้คะแนนคำตอบเทียบกับคำตอบในไฟล์ ตรวจว่าเอกสารที่ไฟล์ระบุมีอยู่ในระบบหรือไม่ แล้วสร้างไฟล์ Excel สรุปผล ใช้ค่าใน `.env` ของ backend และต้อง `az login` ก่อน

วิธีที่ง่ายที่สุดคือเปิดหน้าเว็บ แล้วไปที่ http://127.0.0.1:50610

```
.venv\Scripts\python scripts\qa_eval\qa_eval.py serve
```

ในหน้าเว็บกด รอบใหม่ เพื่ออ่านคำถามจากไฟล์ (เลือกไฟล์หรือใช้ path ใน `config.json`) เลือก sheet แล้วกด ทดสอบและสร้างรายงาน ระบบจะถาม ให้คะแนน ตรวจเอกสาร และสร้างไฟล์ Excel ให้ดาวน์โหลด หน้าเว็บแสดงสรุปราย sheet ผลตรวจเอกสาร และผลรายข้อ กดที่แถวเพื่อดูคำตอบ เอกสารที่ระบบอ้างอิง และไฟล์ในระบบพร้อม path หลังแก้ระบบให้สร้างรอบใหม่แล้วเลือก เทียบกับรอบ เพื่อดูว่าข้อไหนผลเปลี่ยน หรือใช้ ถามใหม่ข้อที่ได้ Partial หรือ Not Pass ในรอบเดิม หน้าเว็บเปิดที่ 127.0.0.1 เท่านั้นและไม่มีการ sign-in เพราะแสดงคำตอบที่มีเนื้อหาจากเอกสารภายใน รันได้ครั้งละหนึ่งงาน

รันทีละขั้นจาก command line ก็ได้

```
.venv\Scripts\python scripts\qa_eval\qa_eval.py --run "รอบแรก" extract
.venv\Scripts\python scripts\qa_eval\qa_eval.py --run "รอบแรก" ask --entra
.venv\Scripts\python scripts\qa_eval\qa_eval.py --run "รอบแรก" grade
.venv\Scripts\python scripts\qa_eval\qa_eval.py --run "รอบแรก" docs
.venv\Scripts\python scripts\qa_eval\qa_eval.py --run "รอบแรก" report
```

- `extract` อ่านไฟล์ตาม `workbook` ใน `config.json` (หรือ path ที่ระบุ) เฉพาะ sheet ที่ขึ้นต้นด้วย `sheet_prefix` (ค่าเริ่มต้น MVP) ข้ามแถว Example และแถวที่ไม่มีคำถาม หน่วยงานและ scope อ่านจากชื่อ sheet เช่น `MVP UC01-1 ทส.บญญ.` คือ บญญ scope UC-01-1 ถ้าชื่อ sheet อ่านไม่ได้ให้กำหนดใน `sheets` และเก็บ hyperlink ของคอลัมน์ ชื่อเอกสาร, Link เอกสาร และ แหล่งข้อมูล ไว้ใช้ตรวจเอกสาร
- `ask` ถามในฐานะผู้ใช้ที่มีสิทธิ์เฉพาะ scope ของ sheet นั้น คำถามที่อ้างถึงคำตอบก่อนหน้าให้ระบุใน `follow_ups` (sheet, แถว และแถวของคำถามก่อนหน้า) ระบบจะถามต่อในบทสนทนาเดียวกัน `--only` เลือก sheet หรือ `sheet|แถว` (ใส่ซ้ำได้) `--again` ถามข้อที่ตอบแล้วใหม่ `--verdict "Partial,Not Pass"` เลือกเฉพาะข้อที่ได้ผลนั้น และ `--entra` เมื่อ `AZURE_OPENAI_API_KEY` ใน `.env` ใช้ไม่ได้
- `grade` ให้คะแนนด้วย `MAIN_DEPLOYMENT` (เปลี่ยนได้ด้วย `--deployment`) เป็น Passed, Partial, Not Pass หรือ Need Discussion พร้อมเหตุผล ข้อที่ถามใหม่จะได้คะแนนใหม่ เอกสารที่เก็บในระบบด้วยชื่ออื่นให้ระบุใน `document_aliases` โมเดลให้คะแนนเนื้อหาและการอ้างอิงเอกสารแยกกัน หน้าเว็บและรายงานใช้กติกาเดียวกัน (`final_grade`) ซึ่งดูสองเรื่อง คือตอบถูกหรือไม่ (โมเดลให้ Passed) และอ้างเอกสารตามไฟล์ Q&A หรือไม่ (ตรง ตรงบางส่วน หรือไฟล์ไม่ได้ระบุเอกสาร) ถูกทั้งสองเรื่องเป็น Passed ตอบถูกแต่อ้างเอกสารไม่ตรงเป็น Partial ตอบถูก citation ผิด อ้างเอกสารตรงแต่ตอบไม่ครบหรือตอบผิดเป็น Partial citation ถูก ตอบไม่ตรง และผิดทั้งสองเรื่องเป็น Not Pass ส่วน Need Discussion คงเดิม grades.json เก็บผลของโมเดลตามเดิม การอ้างอิงจากตารางมีชื่อเป็นคำค้น โมเดลให้คะแนนจึงเห็นชื่อไฟล์ด้วย
- `docs` อ่านชื่อเอกสารและลิงก์ของแต่ละข้อ แล้วหาไฟล์ชื่อเดียวกันใน index (ชื่อ path และ scope ที่เห็นไฟล์) และในโฟลเดอร์ต้นทาง `source_folder` (อ่านอย่างเดียว) บอกว่าไฟล์อยู่ใน scope ของข้อนั้น อยู่คนละ scope มีแต่ในโฟลเดอร์ต้นทาง หรือไม่พบ และ AI อ้างอิงไฟล์นั้นหรือไม่ ลิงก์ SharePoint แบบแชร์ไม่มีชื่อไฟล์ จึงใช้ชื่อในคอลัมน์ ชื่อเอกสาร แทน ถ้าชื่อหาไฟล์ไม่พบแต่ข้อที่ Passed อ้างอิงไฟล์ใดไว้ จะถือว่าไฟล์นั้นคือเอกสารที่ระบุ ชื่อที่ต้องจับคู่เองให้ใส่ใน `document_aliases`
- `report` สร้างไฟล์ที่มีแผ่นสรุป (ต่อ sheet และผลตรวจเอกสารแยกตามผลประเมิน) แผ่นผลรายข้อ และแผ่นเอกสาร (ชื่อเอกสารในไฟล์ Q&A กับไฟล์และ path ในระบบ) คอลัมน์ Sheet และ แถว ตรงกับไฟล์ต้นฉบับ จึงคัดลอกคำตอบกลับไปที่ template ได้

แต่ละรอบเป็นโฟลเดอร์ใน `qa_results` (เปลี่ยนได้ด้วย `--out` ชื่อรอบใช้ `--run` ค่าเริ่มต้น default) `ask` และ `grade` ข้ามข้อที่ทำแล้ว จึงรันซ้ำต่อจากจุดที่หยุดได้ ใช้ `grade --again` เมื่อต้องการให้คะแนนใหม่ทั้งหมด คำตอบและคะแนนมาจากโมเดล ผลแต่ละรอบจึงต่างกันได้บ้าง ควรดูภาพรวมต่อ sheet และให้ผู้ใช้ตรวจทานก่อนบันทึกเป็น User Test Status ไฟล์ผลมีเนื้อหาจากเอกสารภายใน โฟลเดอร์นี้จึงอยู่ใน `.gitignore`

ถ้าต้องการให้คนอื่นอ่านผล ให้ตั้ง `QA_DASHBOARD_PASSWORD` บน backend ที่ `APP_ENV` ไม่ใช่ prod แล้ว deploy `scripts/qa_eval` กับไฟล์ json และ xlsx ของแต่ละรอบใน `qa_results` ไปพร้อมโค้ด backend จะเปิดหน้าเดียวกันที่ `/qa` แบบอ่านอย่างเดียว ไม่มีปุ่มรันหรือ upload ผู้อ่านต้องใส่รหัสผ่านนี้ก่อน และ cookie อยู่ได้ 12 ชั่วโมง เมื่อมีรอบใหม่ต้อง deploy ใหม่ ถ้าจะปิดหน้านี้ให้ลบ setting นี้ Docker image ไม่มีสองโฟลเดอร์นี้ จึงไม่มีหน้า `/qa`

## สิ่งที่ไม่ได้ย้ายมาจาก be-ptt-abdul

- route ของ CAA และ login เดิม (`/abdul/getauth`, `/abdul/initializeb2c`, `/abdul/initializenonb2c`, `/caa/*`) และเมนูตามหน่วยงาน (`/abdul/get_department_menus_by_email`, `/abdul/get_flagship_menus`, `/abdul/get_menus_by_whitelist`) เพราะ BOM v4 ใช้ App Service Authentication และ portal กลางแสดง UC ตาม Entra group ถ้ายังต้องรับ token จาก CAA ให้ตั้ง `AUTH_MODE=jwt`
- `/pis/get_department/<email>` (ตอนนี้ถาม PIS ภายใน backend เท่านั้น)
- `/frontend_settings`, `/frontend_secrets` และการเสิร์ฟไฟล์หน้าเว็บ (`/`, `/assets`) เพราะ BOM แยก UI เป็น web app ของแต่ละ UC
- `/unit_test_keyvault` และการอ่าน key จาก Key Vault ในโค้ด (ใช้ managed identity และ Key Vault reference แทน)
- `prompt_type=external` แบบเดิม (แทนด้วย skill market_news ผ่าน MCP whitelist)
- การตอบแบบ streaming ที่เดิมเปิดได้ด้วย `AZURE_OPENAI_STREAM` (ตอนนี้ตอบครั้งเดียวทั้งก้อน)

## งานที่ยังค้าง

- ตรวจว่า frontend เดิมยังเรียก `/frontend_settings` หรือไม่ ส่วนไฟล์อ้างอิงใช้ `POST /content` ได้ตามเดิม หรือเปิด `/content/<filepath>` ผ่าน server ของ UI พร้อม token
- ตาราง Azure SQL, schema doc และ RLS policy จริง และ Internal MCP (Phase 1 ยังไม่ใช้ ใน .env ของ dev ปิด SQL ไว้)
- ให้ ingestion สร้างตาราง Parquet พร้อมกับการ index ไฟล์ (ตอนนี้รัน `axistant_ingest.tables` แยก) และเพิ่มรูปแบบรายงานอื่นที่ต้องคำนวณตัวเลข
- MCP server ภายนอกที่จะเปิดใช้ พร้อมรายการ tool
- เว็บรัฐบาลไทยโหลดรายการข่าวจาก `/api/` ที่ robots.txt ห้ามบอต ต้องตัดสินใจว่าจะใช้แหล่งข่าวอื่นแทนหรือไม่ (หน้าข่าวเดี่ยวและไฟล์แนบอ่านได้แล้ว ถ้ามี URL ของข่าว)
- ไฟล์แนบที่ยาวกว่า `EXTERNAL_PAGE_MAX_CHARS` ได้เฉพาะช่วงต้น ถ้าต้องอ่านเอกสารยาว เช่น สรุปข่าวการประชุม ครม. ควรเพิ่มการค้นหาช่วงที่ตรงคำถามในไฟล์
- ย้าย agent เว็บไซต์และ MCP ไปใช้ Responses API ถ้าต้องการใช้ gpt-6.1-sol (knowledge agent ใช้ Responses API แล้ว)
- เทียบคุณภาพคำตอบระหว่าง `COMPOSER_SERVICE=router` กับ `main` ด้วยชุดคำถามจริง ก่อนกำหนดค่าใน production
- app registration ของ BFF และการส่ง token จากหน้า UI
- ส่ง trace (route, skill, เวลา) เข้า Application Insights ของ UC และใช้ Content Safety ตาม BOM
- SSE streaming ตาม BOM
- ชุดคำถามทดสอบคุณภาพคำตอบแยกตาม skill ด้วยข้อมูลจริง
- ไฟล์แนบในแชต: อ่าน PDF ที่เป็นภาพสแกนและรูปภาพด้วย Document Intelligence และเก็บตัวไฟล์ใน Blob ถ้าต้องให้ผู้ใช้เปิดไฟล์ต้นฉบับจาก citation ได้ (ต้องขออนุมัติ container หรือสิทธิ์บน Azure)
- งานตั้งเวลา: ปฏิทินวันหยุด ธปท. สำหรับตัวเลือกข้ามวันหยุด ตัวตั้งเวลาภายนอกหรือ Always On ให้รอบตรงเวลา การแชร์งานให้ทั้งหน่วยงาน และการแจ้งเตือนทางอีเมลหรือ Teams
