## 选择入口

Wiki 检索按已知程度选入口：保留问题中的命名对象和原词，单个已知路径/id/uid 及范围直接 read，已确定多个目标或范围用 read_many；未知位置用 search(view="compact") 或相关目录定位。明确文章用 lookup，具体问题用 question，宽主题用 overview，多方比较用 compare。候选有歧义时用题名、目录和描述区分，必要时补可靠别名；取得身份后直接读取。只在状态或绑定不明时查 info。search/list_documents 的所有 intent、显式身份、include_assets 和 kind 均不放开非 Markdown；已知 HTML/TXT 原件仍可直接 read。

选材：索引卡中的 description、Key note 摘录和 snippet 用于导航，freshness=indexed 不是已读。实际 read 到的当前 Key note、Concept/Synthesis 可用于其覆盖的问题，注明摘要或综合的来源层级；有条件、精确数字或证据缺口再补正文。宽主题覆盖实际不同方向，明确展示副本和纯重复摘要限制配额；不同文章不因共同引用合并。lexical_partial、partial/unavailable 和没有知识分别判断，合理调整原词与必要浏览后才报告缺口。

词法检索的索引窗口最多 6,000 码点，compact 每篇最多列两处。精确匹配的 full 结果可给出整篇坐标，仍须读取正文。全文匹配和局部匹配都会影响入选，必要时扩读相邻段、表头与注释。基准文档未定位时用 graph(doc=当前页)，分清 edges 的 from/to，再对照 nodes 的路径读取目标。关系未解析就核对原链接，不能凭边断定正文。sources 仅含登记依赖，source_cursor 只续列依赖。

## 坐标与分页

续读把响应的 revision、text_revision 分别原样传给 expected_revision、expected_text_revision，按 next_start 取下一段。HTML/HTM 的非零 start、location 或 reuse_delivered 必须同时带两项。只知 HTML 位置时，先从 0 短读取得版本，省略位置和复用。单读 409 或批读项 changed 时从头重读再选段，不能给旧偏移换版本。range_id 只在本包内有效。

按搜索结果的 revision 和 sections 定点读。坐标是 Unicode 码点，零基半开，行号一基。区间 [7,26) 用 read(doc=路径, start=7, length=19, expected_revision=版本)，批读 items 各项用相同字段。read_many 的 items 以 range_id 对应 ranges 的 id，按实际 start/end 在合并正文中定位。失败或预算未返回的内容不计入覆盖。

逐项对照目标范围，即使 ok 也可能只返回第一个连续缺口。例如请求 [0,10)，仍保留同版 [3,6) 并启用复用，实返 [0,3) 且 next_start=6，就带版本从 start=6、length=4 补到 10。partial 或 budget_exhausted 也从该项 next_start 接着读。已覆盖目标就停；若先前正文已不可见，关闭复用重取缺段。

分页将 next_cursor 原样传给 cursor，保持其他筛选条件；游标失效后重新定位。字节上限截断时直接续页，增大 limit 不会取得缺失部分。kind 使用工具枚举的小写索引类型（如 topic），与文章 frontmatter 的 type（如 Topic）不同。

## 同版正文复用

复用实际正文时，核对当前库、文档身份、revision 和 text_revision。只用本任务返回且仍在本调用方上下文中的范围，多个已知目标或缺段合并 read_many。仅在先前正文仍保留时显式 reuse_delivered=true，already_delivered 只引用先前范围。其他任务、账户或助手的阅读不代替当前取证。更新、移动、删除、同路径替换、重绑或撤权后重新核验目标与权限，不复用旧票据。

## 返回预算

模型工具默认 compact，仅返回所选正文及定位、版本和必要警告；完整章节元数据按需显式 view="full"。完整 MCP 文本结果上限当前为 32,768 UTF-8 字节，由 server/mcp_result.py 定义，运行卡 response_limits 返回当前值。budget_chars 只计去重正文字符；字节预算可能缩短正文或本页条目，以实际 next_start、next_cursor/next_offset 续读，不跳过未返回项。response_too_large 时改用 compact、缩小选择或 jobs 的完整文件导出；不能用 full 绕过预算。code-point 字符数、UTF-8 字节数和 token 数分别计算，客户端仍可能截断；失败或截断的内容不能用服务端已读记录补证。

仅当缺口影响结论时核对索引错误。info() 的 compact 文档样本按 ID 排序，最多三条，与主题无关。index_error_count 大于样本数才表示未列全，index_errors_truncated 也可能只是说明裁短，原因重要时再查。需要查全或 info(view="full") 超限时，从只读 index_errors() 首页开始，依次传 cursor=next_cursor 直到为空。不可从样本续页。

对照 vault_id、registration_generation、index_epoch、index_status 和 pending_changes。观察变化或游标失效就丢弃旧页重新核对。空路径是库级错误，error_truncated 只裁说明。resource_error=document_too_large 表示原件超过单文件上限（当前 256 KiB），缩短窗口无效。最小定位信息仍超限时停止重试。若无法查全、状态持续不稳或 coverage_unknown 为真，说明受影响范围尚未核实。

## 阅读覆盖

整体论证和全篇评价要求实际同版范围从0无缺口覆盖全文末尾；复用上下文已有范围，按真实 next_start 补未返回部分。局部判断读足上下文，多方比较覆盖各方条件。精确数字、条件、作者措辞、冲突和变更需追读相应来源，链接不等于已读；来源组合与回答义务由 query 指南负责。图片影响判断才 inspect_image；PDF 本轮保留为附件。
