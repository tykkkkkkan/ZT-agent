# 营销自动化 Agent（B 端）与 ZT-agent 的关联架构设计

> 目标：在 ZT-agent（C 端客服）之外，新增一个**营销自动化 Agent（B 端运营）**，
> 技术栈为 **React 前端 + FastAPI 后端 + LangChain 大模型框架**。
> 本文说明它与现有 ZT-agent 在**数据**与**技术**两个层面的关联方式。

---

## 0. 一句话定位

ZT-agent 与营销 Agent **角色隔离、底座共享**：前者服务「顾客咨询转化」，后者服务「企业营销决策」；
通过同一 MySQL 库（agent_db）、同一 DeepSeek 模型与 bge-m3 向量库、以及一张 `customer_signals` 事件表实现解耦协同。

---

## 1. 角色边界（为什么分成两个系统）

| 维度 | ZT-agent（已有） | 营销自动化 Agent（新增） |
|------|------------------|--------------------------|
| 面向对象 | C 端顾客 | B 端运营/商家 |
| 前端 | Vue3(CDN) + Tailwind 客服页 | React 运营控制台 |
| 后端 | Django 5.2 + DRF + 自研 ReAct | FastAPI + LangChain |
| 核心能力 | RAG 问答、订单/库存/钱包工具、SSE 流式 | 销售分析、文案生成、客户分群、活动编排、合规审核 |
| 数据写权限 | 订单/库存/钱包事务（读写） | 仅读业务表 + 写新增 signals/campaigns 表 |

> 不合并的好处：C/B 端权限与事务边界清晰，互不污染；且双栈技术差异本身即面试亮点（证明不止会 Django）。

---

## 2. 数据层关联（核心：同源 MySQL `agent_db`）

FastAPI 用 SQLAlchemy/SQLModel **只读直连**同一个 `agent_db`，复用 ZT-agent 已落地的全部业务表，
无需重复建库、无需 ETL。

### 2.1 现有表 → 营销用途映射

| 现有表 | 关键字段 | 营销侧用途 |
|--------|----------|-----------|
| `orders` | order_no, phone, product_id→products, unit_price, quantity, total_price, status(未发货/已发货/已取消/已退货), cancel_reason, created_at | GMV、复购率、退款率、品类销量榜 |
| `wallet_transactions` | tx_type(收入/支出), category(订单收入/订单退款/提现/手动调账), amount, order_id, created_at | 现金流分析、毛利估算 |
| `company_wallet` | balance | 资金健康度 |
| `products` | name, sku, spec, target_fish, retail_price, wholesale_price, is_active | 选品、定价策略、促销对象 |
| `inventory` | product_id, stock, reserved_stock, alert_line | 库存预警 → 触发清仓/补货营销 |
| `conversations` | session_id, role, content, created_at | 咨询热点挖掘、高意向信号 |
| `knowledge_chunks` | title, category, keywords, content, is_active | 复用企业知识做文案素材/合规校验 |
| `contact_messages` / `custom_requests` | name, phone, message/description, created_at | 线索池 |

### 2.2 新增表（营销侧专属，不碰 ZT-agent 核心事务）

- `customer_signals`：**两个 Agent 协同的契约/事件表**。ZT-agent 识别到「高购买意向 / 高频问题 / 流失风险」时写入；营销 Agent 定时或实时消费，触发对应动作。
- `marketing_campaigns`：营销方案/活动记录（文案、目标人群、渠道、状态）。
- `customer_profiles`（可选）：由 orders+conversations 聚合出的客户画像。

> 设计要点：FastAPI 对 agent_db **默认只读 SELECT**，写只走新增表。避免和 Django 的订单/库存事务打架。

### 2.3 客户信号回流（关键联动点）

```
顾客咨询(Django ZT-agent)
   └─ 写 conversations + 命中规则时写 customer_signals(event_type, payload, created_at)
         └─ FastAPI 扫描 signals → LangChain Agent 生成营销动作
               └─ 写 marketing_campaigns → 运营在 React 后台审核/执行
```

事件表比「A 直接调 B 的 API」更稳：可重放、可审计、解耦部署。

---

## 3. 技术层关联

### 3.1 同一 LLM（DeepSeek，OpenAI 兼容）

复用同一个 `DEEPSEEK_API_KEY`，LangChain 直接对接：

```python
from langchain_openai import ChatOpenAI
llm = ChatOpenAI(
    model="deepseek-chat",
    api_key=os.getenv("DEEPSEEK_API_KEY"),   # 与 ZT-agent 同一密钥
    base_url="https://api.deepseek.com",
    temperature=0.3,
)
```

### 3.2 同一 Embedding + 向量库（bge-m3 / Chroma）

- Embedding 复用 `BAAI/bge-m3`（SiliconFlow endpoint）：
```python
from langchain_openai import OpenAIEmbeddings
embeddings = OpenAIEmbeddings(
    model="BAAI/bge-m3",
    api_key=os.getenv("SILICONFLOW_API_KEY"),
    base_url="https://api.siliconflow.cn/v1",
)
```
- 向量库复用：把 ZT-agent 的 Chroma 以 **server 模式**暴露（`chroma` 服务），两端共用同一 collection；
  或 FastAPI 挂载同一个 `chroma_data` 卷。营销侧用于「相似商品推荐」「文案去重/合规校验」。

### 3.3 鉴权打通（JWT 共用）

Django `simplejwt` 的 `SIGNING_KEY` 与 FastAPI 用同一密钥；React 登录一次拿 JWT，
axios 同时带 `Bearer` 调 `/api/cs`（Django）与 `/api/mkt`（FastAPI）：

```python
from jose import jwt
payload = jwt.decode(token, SIGNING_KEY, algorithms=["HS256"])
```

### 3.4 服务拓扑（docker-compose 升级）

```yaml
services:
  db:      # 现有 MySQL 8.0，agent_db（两后端共用）
  web:     # 现有 Django ZT-agent（C 端）
  mkt:     # 新增 FastAPI 营销 Agent（B 端，只读 db）
  chroma:  # 可选：Chroma server，统一向量服务
  nginx:   # 反代：/api/cs→web, /api/mkt→mkt, /→React 静态
```

### 3.5 LangChain vs 自研 —— 面试金句

> 「ZT-agent 我先**自研** ReAct + Function Calling，是为了吃透 Agent 内核（状态机、工具循环、SSE 流式）；
> 第二个营销 Agent 用 **LangChain**，是为了验证对框架的掌握，并用 LCEL/工具链把多步骤营销工作流工程化。
> 两者互补，正好体现『既懂原理、也会用框架』。」

---

## 4. 协同数据流（端到端）

```
[顾客] --咨询--> [Django ZT-agent] --写--> conversations
                                      `--(命中规则)--> customer_signals
[FastAPI 营销 Agent] --定时扫 signals--> LangChain Agent
   |-- 读 orders/products/inventory --> 销售分析/选品
   |-- 读 knowledge_chunks + Chroma --> 文案生成/合规校验
   `-- 写 marketing_campaigns --> [React 运营后台] --审核--> 执行/推送
```

---

## 5. 落地 MVP 建议（面向面试突出）

范围收敛，先做出「能讲清、能演示」的最小闭环：
1. FastAPI + LangChain Agent，3 个工具：`query_sales`（读 orders）、`read_knowledge`（读知识库）、`generate_copy`（生成营销文案）。
2. React 运营控制台：展示销量榜、库存预警、文案草稿。
3. 只读 `agent_db`，写 `customer_signals` / `marketing_campaigns`。
4. **暂不实接外部推送渠道**（短信/企微），讲成「运营审核后执行」，更真实、更合规。

---

## 6. 风险与注意

- **双栈复杂度**：两套后端=两套部署/依赖。要能讲清「为什么分开」（角色隔离+技术演进展示），而非为分而分。
- **数据一致性**：FastAPI 默认只读，写只走新增表，杜绝与 Django 订单/库存事务冲突。
- **不过度承诺**：避免讲成「全自动投放」，定位为「AI 辅助 + 人工审核」。
- **密钥管理**：DEEPSEEK_API_KEY / SILICONFLOW_API_KEY / JWT_SIGNING_KEY 走 `.env`，不入库。

---

## 7. 关联点速查（面试一句话）

- **数据**：两个后端共用 `agent_db`，营销侧只读业务表 + 写 `customer_signals` 事件表实现解耦协同。
- **模型**：共用 DeepSeek（deepseek-chat）与 bge-m3/Chroma 向量服务。
- **鉴权**：共用 JWT 签名密钥，React 单点登录双后端。
- **框架**：ZT-agent 自研 ReAct 验证原理，营销 Agent 用 LangChain 验证工程化，构成 L5 多智能体能力闭环。

---

## 8. 代码仓库与目录组织（两个 Agent 要放一个文件夹吗？）

**结论：不需要为了「关联」而放进同一套代码。** 两者的关联发生在**数据/基础设施层**（共享 `agent_db`、共享 Chroma、共享 `.env` 密钥），不是代码层依赖。因此：

- 营销 Agent 可以独立成仓库/独立文件夹，与 ZT-agent 互不 import、互不耦合；
- 它们的「联系」靠的是**同一个 MySQL 实例 + 同一份 `.env` 里的 DB 连接串/API Key/JWT 密钥 + 同一张 `customer_signals` 事件表**。

### 8.1 推荐布局 A：同父目录下的「兄弟项目」（最清晰，推荐）

保持 ZT-agent 现有 git 仓库不动，营销 Agent 作为独立兄弟项目；本地用一份根 `docker-compose.yml` 把 `db/web/mkt/chroma/nginx` 一起编排。

```
中渔天下/                         # 父目录（可不建 git，仅本地）
├── ZT-agent/                     # 现有 C 端客服（Django+Vue3，已独立 git 仓库）
│   ├── agent/  config/  ...
│   └── .env                      # 本地开发可保留，但交给根 .env 统一
├── marketing-agent/              # 新增 B 端营销（FastAPI+React+LangChain，独立 git 仓库）
│   ├── backend/                  # FastAPI + LangChain
│   ├── frontend/                 # React 运营控制台
│   └── .env
├── docker-compose.yml            # 根：db + web + mkt + chroma + nginx（推荐放这里）
└── .env                          # 共享：DB 凭据、DEEPSEEK_API_KEY、SILICONFLOW_API_KEY、JWT_SIGNING_KEY
```

优点：两个项目各自独立部署、独立技术栈、独立 git 历史；面试上「两个独立服务、契约=共享 DB」的故事最干净。
注意：根 `docker-compose.yml` 里 `web`/`mkt` 用 `build: ./ZT-agent` 与 `build: ./marketing-agent/backend` 指向各自目录。

### 8.2 推荐布局 B：单一 Monorepo（一个仓库，两个子项目）

若想「一个 `git clone` + 一个 `docker-compose up` 全起来」，可把两者放进同一个仓库的子目录：

```
zhongyu-ai/                       # 单一 git 仓库
├── zt-agent/                     # Django+Vue3（原 ZT-agent 代码搬入）
├── marketing-agent/              # FastAPI+React+LangChain
│   ├── backend/
│   └── frontend/
├── infra/                        # docker-compose.yml + nginx.conf + .env.example
└── README.md                     # 讲清双 Agent 架构
```

优点：一份仓库即完整作品集，部署一条命令；缺点：Django 与 FastAPI 混在同一 git 历史，需约定好目录边界。

### 8.3 不推荐：合并进同一套代码

把 FastAPI 塞进 Django 项目、或反过来，会引入跨框架耦合、依赖冲突、事务边界混乱，**反而削弱「角色隔离 + 技术演进」的面试叙事**。保持进程级（服务级）隔离最佳。

> 一句话给面试官：『两个 Agent 是进程级解耦的两个服务，通过共享的 MySQL 数据底座和事件表协同，代码零耦合——这正是我刻意的微服务式设计。』
