# 景区高山索道检修规程对话检索与持证岗位权限失效 设计文档

## 1. 项目定位与核心目标
- 应用领域：AI/ML - 搜索与推荐
- 工程定位：基于 Python 3.11 纯标准库构建的高山索道检修规程对话检索与持证岗位权限控制系统，集成 SQLite WAL 乐观锁规程发版回切、配置指纹跨模块失效传播与 SHA-256 哈希链审计台账。
- 目标场景：景区高山索道检修技师围绕抱索器、运载索与液压制动提出多轮追问时，系统在检索前置阶段依据特种设备持证等级与 UTC 有效期裁剪规程池，过滤已废止或修订替代条文后输出逐句可溯源的检修核对单，并自动拒答分布外咨询。

## 2. 系统模块划分与调用入口
| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `grip_dialog_lexer` | 多轮追问清洗、全半角与零宽剥离及字符/UTF-8偏移还原 | `POST /api/lexer/normalize` | `src/cableway_ops_rag/grip_dialog_lexer/service.py` | `tests/test_grip_dialog_lexer.py` |
| `license_acl_pruner` | 检索前置持证等级 ACL 裁剪与半开 UTC 窗口校验 | `POST /api/acl/prune` | `src/cableway_ops_rag/license_acl_pruner/service.py` | `tests/test_license_acl_pruner.py` |
| `ropeway_rev_resolver` | 修订链 Tarjan 强连通消环为 DAG 与废止条文阻断 | `POST /api/revisions/resolve` | `src/cableway_ops_rag/ropeway_rev_resolver/service.py` | `tests/test_ropeway_rev_resolver.py` |
| `cable_clause_fuser` | BM25 词项与工况特征向量 RRF 尺度不变多路融合 | `POST /api/rag/ask` | `src/cableway_ops_rag/cable_clause_fuser/service.py` | `tests/test_cable_clause_fuser.py` |
| `lift_ground_check` | Helmholtz 自由能 OOD 拒答与逐句引文溯源校验 | `POST /api/rag/ask` | `src/cableway_ops_rag/lift_ground_check/service.py` | `tests/test_lift_ground_check.py` |
| `ropeway_edition_vault` | WAL 乐观锁发版/废止/回切与 `config_hash` 广播失效 | `POST /api/editions/publish` | `src/cableway_ops_rag/ropeway_edition_vault/service.py` | `tests/test_ropeway_edition_vault.py` |
| `cable_cite_ledger` | SHA-256 哈希链检修核对单台账与 `os.replace` 原子导出 | `GET /api/ledger/entries` | `src/cableway_ops_rag/cable_cite_ledger/service.py` | `tests/test_cable_cite_ledger.py` |
| `lift_rag_eval` | Recall@K、引文可溯率与越权零泄漏率安全离线评测 | `CLI eval` / `POST /api/eval/run` | `src/cableway_ops_rag/lift_rag_eval/service.py` | `tests/test_lift_rag_eval.py` |

## 3. 关键边界条件与防错设计
| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 追问混入全半角、零宽符与组合字符 | 文本归一化后切片回原文发生字符或字节错位 | 构建逐字符 `(raw_char_start, raw_char_end, raw_byte_start, raw_byte_end)` 映射表并精确还原切片 | `src/cableway_ops_rag/grip_dialog_lexer/service.py` | `tests/test_grip_dialog_lexer.py::TestGripDialogLexer::test_zero_width_and_emoji_byte_offset_restoration` |
| 持证到期边缘与混杂时区策略窗 | 闭区间误判或 `Z`/`+08:00` 偏差造成过期放行或重叠漏检 | 统一折算 UTC 纪元秒并按 `[start, end)` 严格半开校验，同时扫描同子系统重叠窗口 | `src/cableway_ops_rag/license_acl_pruner/service.py` | `tests/test_license_acl_pruner.py::TestLicenseAclPruner::test_half_open_utc_boundary_and_window_overlap` |
| 规程修订链存在自环或交叉互引环 | 递归或拓扑解析陷入死循环导致检索挂起 | 执行迭代版 Tarjan 强连通分量扫描，按确定性时间戳拆解弱边为 DAG 并阻断废止条文 | `src/cableway_ops_rag/ropeway_rev_resolver/service.py` | `tests/test_ropeway_rev_resolver.py::TestRopewayRevResolver::test_tarjan_scc_cycle_breaking_and_revoked_block` |
| 异构召回通道数值量纲差异悬殊 | BM25 分值放大后直接吞没工况特征向量排序 | 采用仅依赖通道排名的 RRF 倒数秩融合与稳定平局排序，保证尺度不变性 | `src/cableway_ops_rag/cable_clause_fuser/service.py` | `tests/test_cable_clause_fuser.py::TestCableClauseFuser::test_rrf_scale_invariance_across_channel_scaling` |
| 非索道旅游咨询或无证据生成诱导 | 模型在低证据状态下编造检修步骤或引用失效条文 | 温度缩放校准结合 Helmholtz 自由能阈值拒答，并逐句校验引文版号与词项重合度 | `src/cableway_ops_rag/lift_ground_check/service.py` | `tests/test_lift_ground_check.py::TestLiftGroundCheck::test_helmholtz_ood_rejection_and_ece_reduction` |
| 并发发版与下线废止时版本冲突 | 陈旧请求覆盖新规程或下游缓存继续提供旧条文 | `BEGIN IMMEDIATE` 事务校验 `expected_version`，同步广播新 `config_hash` 失效三处缓存 | `src/cableway_ops_rag/ropeway_edition_vault/service.py` | `tests/test_end_to_end.py::TestEndToEndCablewayRag::test_edition_revocation_broadcast_invalidates_all_caches` |
| 新稿成环或同子系统权限窗重叠 | 矛盾条文或歧义权限窗进入生效版次，值班员查出互相冲突条款 | 发版前以独立探针严格检环并扫描同子系统 `[start, end)` 权限窗重叠，命中即整体拒绝且旧版原样保留 | `src/cableway_ops_rag/ropeway_edition_vault/service.py` | `tests/test_edition_change_receipt.py::TestEditionPublishGuardrails::test_cyclic_draft_publish_fails_and_retains_old_edition` |
| 已生效版次修订互相成环 | 整组停用导致值班员查不到规程，或全保留查出矛盾条款 | 回执按 `TARJAN_SCC_BREAK_EDGE_TO_OLDEST_KEEP_NEWEST_HEAD` 仲裁：断最旧回边、留最新链头，逐条写明可查/阻断依据，成环成员全量入回执并随事务持久化 | `src/cableway_ops_rag/ropeway_edition_vault/service.py` | `tests/test_edition_change_receipt.py::TestEditionPublishGuardrails::test_legacy_cyclic_edition_receipt_records_every_cycle_member` |
| 越权查询或空标注评测集合 | `0/0` 除零异常或隐蔽泄露越权召回候选 | 空相关集与零句输出分桶独立统计，同时严格核查召回列表与引文列表零越权命中 | `src/cableway_ops_rag/lift_rag_eval/service.py` | `tests/test_lift_rag_eval.py::TestLiftRagEval::test_empty_relevant_and_zero_hit_safe_metrics` |

## 4. 核心一致性与工程不变式
- **版本单调与失效广播一致性**：`ropeway_edition_vault` 每次执行发版、条文废止或回切均在 SQLite WAL `BEGIN IMMEDIATE` 锁下严格递增版本号、写入 `sop_active_pointer` 与 `sop_invalidation_events`，并同步调用 `license_acl_pruner`、`ropeway_rev_resolver`、`cable_cite_ledger` 清理旧 `config_hash` 缓存；在线撤条提交成功后三处检索侧缓存立即失效。
- **发版熔断与换版回执不变式**：新稿成环或同子系统权限生效窗重叠时发版整体失败、旧版保留；每次换版均在同一事务内向 `sop_edition_receipts` 持久化 `QueryableClauseReceipt`，逐条写明可查/阻断依据，成环条款成员一条不丢。
- **前置权限裁剪与台账防篡改不变式**：未经 `license_acl_pruner` 放行或经 `ropeway_rev_resolver` 标为 `REVOKED`/`SUPERSEDED` 的条文绝不进入 `cable_clause_fuser`；每笔核对单与拒答记录按 `prev_hash` 串联写入 `cite_ledger_entries`，导出快照先写同目录临时文件再 `fsync` + `os.replace` 原子切换。

## 5. 当前范围与运行边界
- 全栈基于 Python 3.11 标准库离线运行，无外部向量数据库、在线大模型接口或第三方运行时依赖。
- 已知非目标范围：不包含多节点分布式共识锁与实时传感器硬件总线采集，单机并发由 SQLite WAL 事务串行化保障。
