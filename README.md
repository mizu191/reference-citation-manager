# reference-citation-manager

可被 Agent 调用的学术引用管理 Skill。以真实稿件和真实文献库为输入，交付同步、可编辑、可回溯的稿件与参考文献表。

## 功能边界

覆盖引用插入定位、数字编号重排与交叉引用、重复文献归并、格式转换、DOI/元数据核验、正文—参考文献一致性。目标样式由 `case.json`/`task.md`/`resources.yaml` 自动识别：GB/T 7714 输出顺序编码制，APA 输出 author-year 正文与按字母序排列的无编号文献表。语义支撑关系由 Agent 阅读实际来源后填写，脚本不会把题名相似冒充全文证据。

不用于纯语言润色、与引用无关的写作或通用文献检索。

## 快速开始（Harbor 案例）

```bash
python3 /skills/weekly-skill/scripts/run_case.py \
  --case /input/case.json --task /input/task.md \
  --work /app/work --output /app/output
```

随后阅读 `/app/output/review_queue.json` 与实际原文，按 `SKILL.md` 的 schema 写 `/app/work/semantic_decisions.json`，再运行：

```bash
python3 /skills/weekly-skill/scripts/run_case.py \
  --case /input/case.json --task /input/task.md \
  --work /app/work --output /app/output \
  --decisions /app/work/semantic_decisions.json
```

需要在线 DOI 核验时加 `--network`。`--manuscript` 和 `--library` 用于自动发现歧义时显式指定真实文件。

## 目录

```
citation-manager/
├── SKILL.md
├── README.md
├── scripts/
│   ├── citation_engine.py      # 原子操作与一致性同步引擎
│   ├── run_case.py             # 端到端入口、发现/快照/决策/审计/结果
│   └── package_skill.py        # 官网提交白名单打包，排除 .gitignore 等资源
├── resources/
│   └── style_rules.json
├── examples/
│   ├── example_case.json
│   ├── example_manuscript.md
│   ├── example_library.bib
│   ├── example_result.json
│   └── README_example.md
└── tests/
    └── test_skill.py
```

## 依赖

- Python 3.8+；核心功能仅标准库。
- DOCX 可编辑输出需要 `python-docx`；无此包时仍可只读解包 DOCX 并交付 Markdown 镜像，同时标明限制。
- PDF 文本层提取需要系统 `pdftotext`；无文本层需 OCR/人工处理，不会伪装输出。
- `--network` 可选查询 Crossref；单请求超时 5 秒，离线不影响结构整理。

## 主要产物

`manuscript_revised.md`、`references.txt`、`library_normalized.json`、`result.json`、`audit.json`、`dedup_report.json`、`verification.json`、`provenance.json`、`input_snapshot/`、`change_log.md`、`review_queue.json`。

正文参考文献表只列实际被引条目；完整去重库保留未引用条目。输入快照与 SHA-256 用于回溯；动态 `output_contract` 缺字段不会被编造。

## 正确性保证与限制

- 引用范围先展开再映射，缺号/未知 key 立即失败。
- 正文与文末共享 canonical key 和首现顺序；审计不通过不能标 `success`。
- 排除参考文献区、代码、Markdown 链接和 URL；CRLF/BOM 与常见 GBK 输入归一化。
- GB/T 7714/APA 保留 DOI、页码与文献类型；不伪造引用日期。
- 自动文件发现面对复杂目录仍可能需人工指定；DOCX 在原文档包上更新并保留表格/图片，但复杂域、上标及分页仍需渲染复核；PDF 版式不自动还原。

## 测试

```bash
python3 tests/test_skill.py
```

当前公开测试覆盖范围引用、排除规则、缺映射失败、同步审计、CSL/APA、DOCX 回读、语义二遍复核及诚实失败。测试使用本仓库公开 fixture，不是官方固定案例或预提交答案。

## 官网提交打包

官网预检不接受 `.gitignore` 等未声明资源。保留 GitHub 仓库的 `.gitignore`，但用白名单另行生成提交目录；目标目录必须为空，避免静默覆盖：

```bash
python3 scripts/package_skill.py --output /app/work/skill-package
```

随后把该目录同时作为 Playground CLI 的 `--outputs` 与 `--skill` 输入，确保 `outputs/SKILL.md` 和 `results/SKILL.md` 均存在。不要直接打包含 `.git`、缓存或测试临时目录的工作副本。

## 维护

修改格式规则时同步更新 `resources/style_rules.json` 与引擎实现，并增加逐字符回归测试。新增文献来源或稿件格式时，必须同时提供解析、输出与失败路径测试。
