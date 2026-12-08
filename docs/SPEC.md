# 景区高山索道检修规程检索系统 契约与数学规格 (`cableway_ops_rag`)

## 1. 数据结构与字段契约

### 1.1 文本清洗与偏移映射 (`grip_dialog_lexer`)
- 输入：`raw_query: str`、`turns: Sequence[DialogTurn]`。
- 输出：`LexedQuery`，包含：
  - `normalized_query: str`：剥离零宽符（`\u200b`..`\u200f`、`\u2060`、`\ufeff`、`\ufe0f`）及组合音标后执行 NFKC 全半角归一化的文本。
  - `char_map: tuple[tuple[int, int, int, int], ...]`：长度等于 `len(normalized_query)`，每项为 `(raw_char_start, raw_char_end, raw_byte_start, raw_byte_end)`。
  - 不变式：对任意合法归一化区间 `[i, j)`，调用 `slice_raw_by_norm(i, j)` 返回 `raw_query[c0:c1]` 且其 UTF-8 字节区间 `[b0, b1)` 与 `raw_query.encode("utf-8")[b0:b1]` 逐字节相等。

### 1.2 持证权限与半开 UTC 窗口 (`license_acl_pruner`)
- 持证等级序：`JUNIOR_TECH (1) < INTERMEDIATE_TECH (2) < SENIOR_TECH (3) < SAFETY_DIRECTOR (4)`。
- 所有时间字段统一解析为 UTC 纪元秒。有效区间判定严格遵循半开集合 `[start_epoch, end_epoch)`：
  - `query_epoch == start_epoch` 判定为有效；
  - `query_epoch >= end_epoch` 判定为过期（`CERT_EXPIRED` 或 `CLAUSE_WINDOW_EXPIRED`）。
- 重叠检测：同一子系统内两策略窗满足 `start_b < end_a`（在按 `start` 排序后）判定为重叠（`ACL_POLICY_WINDOW_OVERLAP`）；首尾相接 `start_b == end_a` 不误报重叠。

### 1.3 修订图与状态阻断 (`ropeway_rev_resolver`)
- 修订关系边：`older_clause -> newer_clause`（由 `newer.supersedes` 推导）。
- 采用迭代 Tarjan 算法识别全部大小 `> 1` 的强连通分量及自环节点。
  - `strict_cycles=True` 时抛出 `RevisionCycleError` 并携带完整环路径。
  - `strict_cycles=False` 时按 `(updated_at_utc, src_clause_id, dst_clause_id)` 字典序断开最旧边生成确定性 DAG。
- 所有 `status == "REVOKED"`、`status == "SUPERSEDED"` 或存在出边指向活跃新条文的旧条文全部进入 `blocked_clauses`，禁止参与后续召回与引用。

## 2. 核心数学公式与数值容限

### 2.1 多路尺度不变 RRF 融合 (`cable_clause_fuser`)
- 工况特征向量缩放投影：
  $$v = \left(\frac{\text{wind}}{25},\ \frac{T + 30}{60},\ \text{load\_ratio},\ \text{icing\_risk},\ \frac{\text{altitude}}{4500}\right)$$
- 通道独立排名后计算倒数秩融合与温和 IPS 纠偏：
  $$\text{RRF}(d) = \left(\frac{w_{\text{bm25}}}{k + r_{\text{bm25}}(d)} + \frac{w_{\text{cond}}}{k + r_{\text{cond}}(d)}\right) \cdot \left(1 + 0.02 \cdot (\min(2.5, \text{pos}^\gamma) - 1)\right)$$
- 尺度不变性约束：对任意常数 $\alpha > 0,\ \beta > 0$，将 BM25 分数乘以 $\alpha$ 或将余弦相似度乘以 $\beta$ 后，候选排名序列保持完全一致。

### 2.2 温度缩放与 Helmholtz 自由能 OOD 判定 (`lift_ground_check`)
- 平移温度缩放 Softmax（防上溢）：
  $$p_k = \frac{\exp((z_k - \max_j z_j)/T)}{\sum_j \exp((z_j - \max_i z_i)/T)},\quad T > 0$$
- Helmholtz 自由能：
  $$E(z; T) = -T \cdot \left(\frac{\max_j z_j}{T} + \log \sum_k \exp\left(\frac{z_k - \max_j z_j}{T}\right)\right)$$
- 拒答条件：`E(z; T) > ood_free_energy_threshold` 或 `domain_term_hits < min_domain_token_hits` 时输出 `decision_status="REFUSED"`、`reason_code="OOD_NON_ROPEWAY_QUERY"`。

## 3. 退化原因码表
| 原因码 | 触发模块 | 语义 |
|---|---|---|
| `CERT_EXPIRED` | `license_acl_pruner` | 当前 UTC 时间已到达或超过持证 `valid_until`（半开上界） |
| `ROLE_LEVEL_INSUFFICIENT` | `license_acl_pruner` | 技师持证等级低于条文或有效策略窗要求 |
| `ACL_POLICY_WINDOW_OVERLAP` | `license_acl_pruner` | 同子系统存在交叠的半开生效策略窗 |
| `BLOCKED_REVOKED_CLAUSE` | `ropeway_rev_resolver` | 条文处于已废止状态，禁止召回与引用 |
| `EMPTY_ELIGIBLE_POOL` | `cable_clause_fuser` | ACL 与版本过滤后无合法条文可供检索 |
| `OOD_NON_ROPEWAY_QUERY` | `lift_ground_check` | Helmholtz 自由能超阈值或缺少索道域词项 |
| `STALE_VERSION_CONFLICT` | `ropeway_edition_vault` | 乐观锁 `expected_version` 与当前激活版本不一致 |
| `EMPTY_RELEVANT_SET` | `lift_rag_eval` | 评测样本无正例标注（如拒答/越权用例），跳过 Recall 分母除零 |
