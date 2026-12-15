# แผนทดลองย้าย Web Search fallback ไปเป็น Foundry agent

ฉบับวันที่ 15 ธันวาคม 2569

## เป้าหมายและขอบเขต

ทดลองย้าย Web Search fallback (`WebSearchRunner` ใน `backend/uc01_chat/web_search.py`) จากการเรียก Responses API ตรงด้วย tool `web_search` ไปเรียก prompt agent ใน Foundry project `ai-dev-makav-axistant` ส่วนอื่นของแอป ได้แก่ router, composer, AG-01, web agent และ MCP agent ยังเรียกโมเดลแบบเดิม

เลือกส่วนนี้เพราะใช้ Responses API อยู่แล้ว ไม่เกี่ยวกับ ACL รายผู้ใช้ คำค้นถูกส่งไป Bing อยู่แล้ว ถูกเรียกเฉพาะตอนเว็บในรายการปฏิเสธการเปิดหน้า และถ้าล้มเหลวระบบคืนรายการว่างแล้วตอบจากแหล่งอื่นต่อได้ ความเสี่ยงต่อผู้ใช้จึงต่ำ

คำถามที่การทดลองต้องตอบมี 4 ข้อ

1. ผลค้นหา แหล่งอ้างอิง และเวลาตอบเท่าเดิมหรือไม่
2. แก้ instructions ใน Foundry แล้วมีผลโดยไม่ต้อง deploy แอปจริงหรือไม่
3. tracing ใน Foundry ช่วยดูปัญหาได้ดีกว่า log ของแอปหรือไม่
4. ค่าใช้จ่ายต่อครั้งต่างจากเดิมหรือไม่

## สภาพปัจจุบัน

ตรวจแบบอ่านอย่างเดียวเมื่อวันที่ 15 ธันวาคม 2569

- Foundry resource `ai-dev-makav-axistant-resource` (Southeast Asia) มี project `ai-dev-makav-axistant` อยู่แล้ว endpoint คือ `https://ai-dev-makav-axistant-resource.services.ai.azure.com/api/projects/ai-dev-makav-axistant`
- project ยังไม่มี capability host จึงยังไม่ได้ตั้ง agent แบบ Standard setup ข้อมูล conversation ของ agent จะเก็บใน Cosmos DB ที่ Microsoft ดูแลนาน 60 วัน แต่การทดลองนี้เรียกด้วย `store=False` และไม่ใช้ conversation จึงไม่มี response ถูกเก็บ สิ่งที่เก็บใน project มีเพียงนิยามของ agent
- managed identity ของแอป (`id-dev-makav-axistant-backend`) มีสิทธิ์ Cognitive Services OpenAI User บน resource เท่านั้น ยังไม่มีสิทธิ์ Foundry User บน project ซึ่งจำเป็นสำหรับการเรียก agent
- project เชื่อม Application Insights ไว้แล้ว (connection `aidevmakavaxistantreshn3vhp`) จึงเปิด tracing ได้โดยไม่ต้องสร้าง resource ใหม่
- รายการเว็บภายนอกมี 7 เว็บ คือ bangkokbiznews.com, energynewscenter.com, eppo.go.th, erc.or.th, thaigov.go.th, thaipublica.org และ thansettakij.com ยังห่างจากเพดาน 100 โดเมนของ `allowed_domains` มาก

ตอนนี้แต่ละครั้งที่ค้น แอปส่งค่าเหล่านี้ไปพร้อมคำขอ คือ model `gpt-6.1-terra`, instructions, tool `web_search` ที่ตั้ง `user_location` เป็นไทยและ `allowed_domains` เป็นเฉพาะเว็บที่ปฏิเสธในรอบนั้น, รูปแบบผล `json_schema` ของ `Findings` และ `max_output_tokens` 8000 จากนั้นโค้ดเก็บเฉพาะผลที่ที่มาอยู่บนเว็บที่ปฏิเสธและเป็นหน้าที่ tool เปิดหรือค้นเจอจริง ผลทดสอบบน Azure หลัง deploy 6d04d134 คือคำถามข่าวการประชุม ครม. 34 วินาที คำถามที่ระบุ URL 14 วินาที ใช้ input ประมาณ 36,000 ถึง 46,000 token ต่อครั้ง

## ข้อจำกัดที่ต้องออกแบบรอบ

agent กำหนด model, instructions และ tools ไว้ใน agent version ส่วนตอนเรียก ตัวอย่างในเอกสารส่งเพียง input กับ `agent_reference` เอกสารไม่ได้ระบุว่าพารามิเตอร์ใดถูกปฏิเสธ แต่ integration ของผู้พัฒนารายอื่นรายงานว่า `tools`, `text` และ `instructions` ส่งพร้อม agent ไม่ได้ ส่วน structured inputs ใช้แทนค่าได้เฉพาะช่องที่เอกสารระบุ คือ instructions, File Search, Code Interpreter, MCP และ filter ของ Foundry IQ ไม่มี filter ของ web search

ดังนั้นแผนนี้ตั้ง `allowed_domains` ของ agent เป็นทั้ง 7 เว็บแบบคงที่ แล้วบอกเว็บที่ปฏิเสธในรอบนั้นไว้ในข้อความ input โค้ดยังกรองผลให้เหลือเฉพาะเว็บที่ปฏิเสธเหมือนเดิม ผลจากเว็บนอกรายการจึงกลับมาไม่ได้ทั้งจาก filter ของ agent และจากโค้ด

มีสามเรื่องที่เอกสารยังไม่ยืนยันและต้องทดสอบก่อนเขียนโค้ด

1. `WebSearchTool` ใน agent รับ `filters.allowed_domains` ได้หรือไม่ เอกสาร agent แสดงเพียง `user_location` และแนะนำให้จำกัดโดเมนผ่าน Bing Custom Search แม้ SDK จะมีคลาส `WebSearchToolFilters` ก็ตาม
2. ตั้งรูปแบบผลเป็น `json_schema` ใน agent หรือส่งพร้อมคำขอได้หรือไม่ ถ้าไม่ได้ ให้ใส่ schema ไว้ใน instructions ด้วย `schema_instruction` แล้วอ่านผลด้วย `parse_model` ซึ่งดึง JSON ออกจากข้อความได้อยู่แล้ว
3. ถ้าเรียกโดยไม่ระบุ version จะได้ version ล่าสุดหรือไม่ เอกสาร REST ไม่ได้บอก ถ้าต้องระบุ version การแก้ instructions จะต้องเปลี่ยน app setting ด้วย ซึ่งยังไม่ต้อง deploy แต่แอปจะ restart

ถ้าข้อ 1 ไม่ผ่าน มีทางเลือกสองทาง ทางแรกคือไม่ใส่ filter แล้วพึ่ง instructions กับตัวกรองในโค้ด ผลจากเว็บอื่นจะถูกทิ้งมากขึ้นและเปลือง token ทางที่สองคือ Bing Custom Search ผ่าน toolbox ซึ่งต้องสร้าง Bing resource ใหม่และใช้เงื่อนไข Grounding with Bing ที่ไม่ครอบคลุมด้วย Data Protection Addendum ของ Microsoft ถ้าทั้งสองทางรับไม่ได้ให้หยุดการทดลอง

เรื่องข้อมูล การค้นเว็บของ agent ยังส่งคำค้นออกนอกขอบเขต compliance ของ Azure เหมือนวิธีปัจจุบัน ไม่ดีขึ้นและไม่แย่ลง

## ขั้นตอน

1. ขออนุมัติงานบน Azure ตามหัวข้อถัดไปก่อนเริ่ม
2. ทดลองในเครื่องโดยยังไม่แก้แอป สร้าง agent `axistant-web-search` version 1 ด้วย instructions เดียวกับ `WEB_SEARCH_INSTRUCTIONS` model `gpt-6.1-terra` และ tool web search ที่จำกัด 7 เว็บ แล้วเรียกด้วย `agent_reference` และ `store=False` ทดสอบแบบเดียวกับตอนเพิ่ม Web Search fallback คือรันแอปในเครื่องโดยให้ thaigov, กรุงเทพธุรกิจ และไทยพับลิก้าตอบ 403 เหมือนที่เกิดบน Azure แล้วถามคำถามชุดเดิม บันทึกจำนวนผล ผลที่ถูกทิ้ง เวลา และ token เทียบกับวิธีปัจจุบัน พร้อมตอบสามเรื่องที่ยังไม่ยืนยันข้างต้น ขั้นนี้ต้องติดตั้ง `azure-ai-projects` 2.3.0 ขึ้นไปใน venv แยกบนเครื่องผู้พัฒนาเพื่อสร้าง agent ส่วนตอนเรียก agent ให้ลองใช้ `openai` ที่แอปมีอยู่แล้วชี้ไปที่ endpoint ของ project ถ้าใช้ได้ แอปบน F1 ก็ไม่ต้องเพิ่ม package
3. ถ้าขั้นที่ 2 ผ่าน เพิ่มโหมด agent ใน `WebSearchRunner` โดยเปิดด้วย setting ใหม่ `EXTERNAL_WEB_SEARCH_AGENT` (ชื่อ agent ค่าว่างคือใช้วิธีเดิม) ผลลัพธ์ยังเป็น `Findings` ชุดเดิม ใช้ตัวกรองในโค้ดและงบเวลาของ skill เหมือนเดิม เก็บ instructions และสคริปต์สร้าง agent ไว้ใน repo เพื่อสร้าง agent ใหม่ได้เสมอ เพิ่ม test ว่าคำขอโหมด agent มี `agent_reference` ไม่มี `tools` และ input ระบุเว็บที่ปฏิเสธ
4. deploy โดยเว้น setting ว่างไว้ พฤติกรรมจึงยังไม่เปลี่ยน จากนั้นตั้ง `EXTERNAL_WEB_SEARCH_AGENT` บน Azure แล้วตรวจ 4 กรณีเดิมผ่าน `/conversation` ได้แก่ คำถามข่าว ครม. 8 ธันวาคม คำถามต่อเนื่อง "หาจากภายนอกได้มั้ย" คำถามที่ระบุ URL และ scope ที่ไม่มีเว็บภายนอก อ่าน log ของแอปและ trace ใน Foundry ประกอบกัน
5. สร้าง agent version 2 ที่แก้ instructions เล็กน้อย เช่น จำกัดจำนวนผลต่อเว็บ แล้วดูว่าแอปใช้ version ใหม่โดยไม่ deploy หรือไม่
6. สรุปผลตามเกณฑ์ด้านล่างและตัดสินใจว่าจะใช้ต่อ ขยายไปส่วนอื่น หรือถอยกลับ

ประมาณการเวลาทำงานคือขั้นที่ 2 ครึ่งวัน ขั้นที่ 3 หนึ่งวันรวม test และขั้นที่ 4 ถึง 6 ครึ่งวัน ไม่นับเวลารออนุมัติ

## งานที่ต้องอนุมัติ

1. สร้าง agent `axistant-web-search` และ version ถัดไปใน project `ai-dev-makav-axistant`
2. มอบสิทธิ์ Foundry User (ชื่อเดิม Azure AI User) บน project ให้ `id-dev-makav-axistant-backend`
3. มอบสิทธิ์เดียวกันให้บัญชีผู้พัฒนาที่ใช้ทดลองในเครื่อง ถ้ายังไม่มี
4. ติดตั้ง `azure-ai-projects` ใน venv แยกบนเครื่องผู้พัฒนา
5. deploy โค้ดโหมด agent และตั้ง app setting `EXTERNAL_WEB_SEARCH_AGENT` บน be-axistant (แอปจะ restart)

ไม่ต้องสร้าง Azure resource ใหม่ เว้นแต่ข้อ 1 ในหัวข้อข้อจำกัดไม่ผ่านแล้วเลือกใช้ Bing Custom Search

## เกณฑ์ตัดสิน

ถือว่าผ่านเมื่อครบทุกข้อต่อไปนี้

1. 4 กรณีทดสอบได้คำตอบที่อ้างอิง thaigov หรือไทยพับลิก้าได้เหมือนเดิม และไม่มีผลจากเว็บนอกรายการผ่านตัวกรองในโค้ด
2. เวลาตอบไม่เกินเดิมเกิน 20 เปอร์เซ็นต์ คือคำถามข่าว ครม. ไม่เกินประมาณ 40 วินาที และไม่ชน `SKILL_TIMEOUT_SECONDS` 60 วินาที
3. token ต่อครั้งไม่เกินเดิมเกิน 20 เปอร์เซ็นต์
4. trace ใน Foundry แสดงคำขอและการค้นของ tool ได้ครบ
5. แก้ instructions ใน Foundry แล้วมีผลโดยไม่ต้อง deploy
6. เมื่อ agent ใช้ไม่ได้ เช่น ถูกลบหรือไม่มีสิทธิ์ แอปเขียน warning ใน log คืนรายการว่าง และยังตอบจากแหล่งอื่นได้

## ความเสี่ยงและการถอยกลับ

ถอยกลับได้ทันทีด้วยการล้างค่า `EXTERNAL_WEB_SEARCH_AGENT` แอปจะกลับไปเรียก Responses API ตรงหลัง restart ถ้าตัดสินใจไม่ใช้ต่อ ให้ลบ agent และถอนสิทธิ์ Foundry User ออก

ความเสี่ยงหลักคือ instructions จะอยู่สองที่ คือใน Foundry และใน repo ถ้ามีคนแก้ใน portal โดยไม่แก้ใน repo การสร้าง agent ใหม่จะได้ instructions เก่า จึงควรตกลงกันว่าแก้ที่ไหนเป็นหลัก ความเสี่ยงรองคือการเปลี่ยนแปลงของ Foundry เอง เอกสารยังไม่ตรงกันในบางจุด เช่น host ของ endpoint และชนิดของ tool (`web_search` กับ `web_search_preview`) จึงต้องยึดผลทดสอบจริงในขั้นที่ 2

## แหล่งอ้างอิง

- [Use web search tool in Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/tools/web-search)
- [Customize agent behavior at runtime with structured inputs](https://learn.microsoft.com/en-us/azure/foundry/agents/how-to/structured-inputs)
- [Build with runtime components in Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/runtime-components)
- [Quickstart: Create a prompt agent](https://learn.microsoft.com/en-us/azure/foundry/agents/quickstarts/prompt-agent?tabs=python)
- [Web search with the Responses API](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/web-search)
- [Quotas, limits and regions for Foundry Agent Service](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/limits-quotas-regions)
- [Foundry Agent Service pricing](https://azure.microsoft.com/en-us/pricing/details/foundry-agent-service/)
- [LiteLLM pull request 47704 (พารามิเตอร์ที่ Foundry ปฏิเสธเมื่อระบุ agent)](https://github.com/BerriAI/litellm/pull/47704)
