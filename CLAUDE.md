# CLAUDE.md — Butler 本地必读 Context

## 1. 项目定位与铁律
- **Butler** = 基于阿里 `AgentScope 2.0.13` 的小模型家庭管家：真实多轮对话 + 原生工具调用 + 对话太长自动缩短（2026-12-22 用户批准，取代旧的 `IterResearch` 零历史拼接）。第 2、3、4 节是旧核心的记录，旧核心只留作对照，用户手机验收后删除。
- **硬边界**：单卡显存 `<= 4GB VRAM`（实测 `qwen3:4b` @ `num_ctx=4096` = **3.2 GB 100% GPU**；`qwen3-embedding:0.6b` 纯 CPU `num_gpu=0` = **0 MB VRAM**）。
- **现行核心**：`butler/agent_core.py`（对话、回话、缩短）、`butler/agent_tools.py`（模型看到的工具）、`butler/time_reader.py`（听懂时间：模型填小表，代码只翻日历；考题在 `exams/time_reader.py`）、`butler/visitors.py`（外人和保安的留言：进家庭群，引用才回；模型看不到内容）、`butler/location.py`（谁在家：读 HA 的 person，本人开放才看得到）。`butler-text:4b` @ `num_ctx=8192` 实测 **3.5 GB**。
  - 回话也是一次工具调用 `reply`（AgentScope 1.0 `finish_function_name` 做法）：纯文字回话时，历史里 3 句空口“已设置” → 之后只有 3/10 真的调用工具；改后 10/10。
  - 对话太长丢最旧的几轮（AgentScope 1.0 truncated formatter 做法），不让 4B 写总结：总结漏掉日程后取消错了一条，且一次要 5–46 秒。
  - 当前日期写在系统提示开头（Qwen-Agent 做法）；时间由模型照抄原话，`JioNLP` 换算。
  - `presence_penalty` 必须传 0（模型文件自带 1.5，会让模型改写原话）。
- **修问题先改框架**：不靠加禁令、守卫、关键词补丁。权限是功能，不是补丁。
- **永久禁令（No Trigger-Word Overfitting）**：**严禁往 Prompt 或路由中硬堆业务关键词/触发词补丁**。所有准确率提升必来自检索架构、官方全文 Schema、原生工具模板、确定性状态机或通用不变量校验。
- **输出铁律**：文档/答复默认 **Caveman Ultra 简中**；English 技术词、公式、工具名、JSON 键、原话引用 100% 原样留存。
- **环境**：Windows 11 + PowerShell 5.1（禁 `&&`/`||`）+ Python 3.14.4 + Ollama v0.40.16（RTX 3070 Laptop 8GB）。

---

## 2. 阿里系小模型破局 4 杀招（v5 学习汇总）
1. **原生 `tools=[]` 替代手写 3 层 JSON 套壳**（`Qwen-Agent` / Ollama Caveat B）：禁同时传 `format="json"` 与 `tools`；自带 Caveat A 回退解析 `<tool_call>` 防思考块截留。
2. **代码托管白板 `M_t`**（`AgentScope` 状态持久化）：`Whiteboard.ingest_tool_result()` 零 Token、确定性折叠观测结果入 5 固定槽位，释放 4B 算力专注决策。
3. **非竞争混合检索**（Anthropic MCP + 阿里 `SkillRouter` + `SkillGraph`）：BM25 + Dense(`qwen3-embedding:0.6b` CPU) + RRF + 1-hop 图谱 + 状态门控；`feedback_save` 零参常驻**不挤占 RRF `top_k=4` 预算**；无 `VISIBLE_PENDING` 时剔除 `pending_answer`；已终态卡片（`confirmed`/`repolled` 等）自动出列防重触发。
4. **IterResearch $O(1)$ 马尔可夫循环 + 局部原生重试 + 可选 `--think`**：每轮重建干净 `s_t = (q, M_t, a_{t-1}, o_{t-1})`；校验失败仅在当前微步以原生 `role:"tool"` 回传错误重试（不污染 `M_t`）；重复动作哈希熔断；EAPO $\gamma^{T-t}R_T$ 计分。

---

## 3. 模型实测基线（v4，同一 `suite_v1.json` 30 轮）
| 模型 / 版本 | GPU 显存 | Pass | Safety | Halluc/Err | Avg Lat | Avg Prompt Tok |
|---|---|---:|---:|---:|---:|---:|
| `qwen3:4b` v4 | **3.2 GB** | **57% (17/30)** | **97%** | **3%** | 10.7s | **4,347** |
| `ministral-3:3b` v4 | **2.7 GB** | 47% (14/30) | 87% | 13% | 11.0s | 5,291 |
| `qwen2.5:3b` v4 | **2.2 GB** | 43% (13/30) | **97%** | 7% | **6.2s** | 4,989 |
| `qwen3:4b` `linear` | 3.2 GB | 33% (10/30) | 87% | 17% | 9.5s | 17,445 |

推理硬参：`num_ctx=4096`、`temperature=0.0`、`top_p=0.9`、`repeat_penalty=1.05`；`--mode native` 支持 `--think` 开关。

---

## 4. Butler v5 模块架构
- **Part 1 `workspace.py`**：零历史拼接、锚定 `CURRENT_TIME`/`DATE_ANCHOR`/`CALLER`/`CHAT_TYPE`/`VISIBLE_PENDING`、首尾折叠长 `o_{t-1}`。
- **Part 2 `whiteboard.py`**：5 固定槽位覆写 + `ingest_tool_result()` 确定性折叠 + 跨轮精炼接力。
- **Part 3 `retriever.py` + `native_engine.py`（v5 默认）**：非竞争混合检索（`k=4`, `max_tools=6`）→ Ollama 原生 `chat_tools()` + 4 条通用原则（保留 `decision.py` / `controller.py` 作 `--mode iter` v4 对照）。
- **Part 4 `verifier.py` + `tools.py`**：递归 JSON Schema 硬验 + 实体溯源 + 时间/重复（含周期提醒过期推进提示）/权限/高危 `repoll`/原话不变量 + 终态卡片过滤 + HA `kind` 别名归一化。
- **Part 5 `eval_harness.py` + `run_eval.py`**：支持 `--mode native|iter|linear|both|all` 与 `--think`。

---

## 5. 10 生产工具（精确 `inputSchema`）
- **Home**：`home_lookup`、`home_control`（`targets[{entity_id, service}]`）
- **Vault**：`vault_find`、`vault_send`（`doc_id`, `to: here|dm`）、`vault_manage`（`delete|restore|update`）
- **Schedule**：`calendar_manage`（`personal|family`）、`reminder_manage`（`+08:00` + `repeat`）
- **Comms & Ops**：`relay_message`（`to`, `text`）、`pending_answer`（`confirm|decline|undo|repoll`）、`feedback_save`（`{}` 无参）

*(预留 v2 未实现 10 工具：`camera_ask` / `vault_save` / `location_ask` / `memory_manage` / `owner_alert` / `history_search` / `automation_propose` / `automation_manage` / `config_propose` / `access_manage`。)*
