---
name: reference-citation-manager
description: 用于学术论文、综述、学位论文与研究报告中真实稿件和文献库的引用整理：按论断插入/定位引用，按首次出现顺序重排编号并同步文末列表，归并重复文献并说明依据，在 BibTeX/RIS/EndNote/CNKI/CSL-JSON 与 GB/T 7714—2015、APA 7 间转换，核验 DOI 与元数据，并逐条记录论断—来源证据。纯语言润色、与引用无关的写作或通用文献检索不触发本 Skill。
---

# 参考文献与引用管理

本 Skill 用确定性脚本完成解析、去重、编号、格式与审计；Agent 只负责必须阅读上下文和原文才能完成的判断。目标是交付**真实生成、可继续编辑、可回溯、状态诚实**的稿件和文献表，不是一段看似合理的文字说明。

## 1. 强制执行顺序

先读 `/input/case.json` 与 `/input/task.md` 的实际内容；材料路径以 `case.json`、`environment/resources.yaml` 和真实文件为准。不得从文件名或领域标签补造内容，不得使用预制案例答案。

### 第一步：立即产出基线（不要先长时间讨论）

```bash
mkdir -p /app/work /app/output
python3 /skills/weekly-skill/scripts/run_case.py \
  --case /input/case.json --task /input/task.md \
  --work /app/work --output /app/output
```

脚本会读取真实稿件与文献库、保留输入快照及 SHA-256、解析原参考文献区、去重、按正文首现顺序同步正文与文末列表，并立即写入 `result.json`。即使失败，也保留 `failed/partial` 结果和 `failure.log`。

只有自动发现存在歧义时才使用 `--manuscript PATH` / `--library PATH` 明确纠正；不要无理由覆盖自动发现。

### 第二步：阅读实际材料，完成判断性复核

读取：

- `/app/output/review_queue.json`：逐论断—文献复核队列；
- `/app/output/dedup_report.json`：自动合并和中置信歧义；
- `/app/output/library_normalized.json`：全部规范条目与别名；
- `/app/output/verification.json`：本地 DOI/元数据检查；
- 原稿、原参考文献及可用的原始 PDF/全文。只有题名/摘要时，不得宣称已核验全文结论。

把决定写到 `/app/work/semantic_decisions.json`：

```json
{
  "bibliography_key_map": {"旧正文号": "library_normalized.json 中的 key"},
  "insertions": [
    {"sentence_exact": "原稿中完整且唯一的论断句", "keys": ["真实文献 key"]}
  ],
  "claim_reviews": [
    {"citation_id": "c001", "key": "真实文献 key", "status": "matched|weak|mismatch|unverified",
     "evidence": "所读题名/摘要/全文如何支撑或不支撑该论断",
     "source_excerpt": "原文短摘或准确定位；不得编造"}
  ],
  "additional_changes": [],
  "manual_review": [],
  "uncertainties": [],
  "summary": "实际完成内容、证据范围与限制"
}
```

- `bibliography_key_map` 仅在自动映射错误时修正；同名作者的不同文献不能因作者相同而合并。
- 新插入引用必须落在**具体论断句的句末标点之前**；一句多引按新编号升序，不把多个论断统一堆到段尾。
- 数字、比例、他人观点、方法出处和具体结论需要来源；常识不强行插引。
- `claim_reviews` 的 `citation_id + key` 必须对应队列中的每一对；未读来源填 `unverified`，只有题名相关填 `weak`，不能为了 `success` 伪造 `matched`。第二遍插入新引用使 `citation_id` 位移时，唯一 `key` 可自动匹配；同一 key 出现多个论断时必须用 `claim` 精确区分。
- 不需要在 `semantic_decisions.json` 里写 `status`。当结构审计通过、所有论断—来源对均已复核、无 `errors`、无 `manual_review` 时，脚本自动判定 `success`。
- 对中置信去重和元数据冲突逐项给出保留/修改理由；没有证据就不合并、不补齐。

### 第三步：重跑并验收

```bash
python3 /skills/weekly-skill/scripts/run_case.py \
  --case /input/case.json --task /input/task.md \
  --work /app/work --output /app/output \
  --decisions /app/work/semantic_decisions.json
```

需要 DOI 在线核验时，在预算允许下加 `--network`；失败或超时保持 `unresolved/unverified`，不得当作已核验。若自动发现已确认正确，第二遍不要换输入文件。

最后读取 `/app/output/audit.json`、`result.json` 和成品本身。`audit.ok=false`、缺映射、编号不连续、正文与文末 key 集合不一致时，必须继续修复或保持 `partial`。DOCX/PDF 任务有 office-renderer 时生成 PDF/PNG 预览并检查；不能用纯文本改名冒充 DOCX/PDF。

## 2. 产物契约

`/app/output/` 至少包含：

| 文件 | 内容 |
|---|---|
| `manuscript_revised.md` | 可编辑同步稿件；DOCX 任务另有 `.docx`，LaTeX 任务另有 `.tex` |
| `references.txt` | 仅含正文实际引用、按首现顺序编号的 GB/T 7714 文献表 |
| `library_normalized.json` | 全量去重条目、别名和元数据冲突，含未被引用的文献 |
| `result.json` | `case_id`、状态、产物、逐条来源映射、修改、边界与异常 |
| `audit.json` | 编号连续性、正文/文末集合一致性、语义覆盖、动态契约检查 |
| `dedup_report.json` | 每条合并或待复核决定及依据 |
| `verification.json` | DOI/字段核验；在线结果与本地结果分开 |
| `provenance.json`、`input_snapshot/` | 原始输入定位、快照、哈希与文件发现依据 |
| `change_log.md`、`review_queue.json` | 可阅读修改记录与未解决事项 |

`result.json` 必须含 `case_id` 和 `case.json` 中 `output_contract` 的全部字段。基础字段为：

```json
{
  "case_id": "...",
  "status": "success|partial|failed",
  "summary": "...",
  "target_artifact": {"manuscript": {}, "references": {}, "library": {}},
  "fact_source_map": [
    {"citation_id": "c001", "claim": "...", "citation": "[1]", "key": "...",
     "source_ref": "...", "source_locator": "DOI/URL/key", "source_excerpt": "...",
     "evidence": "...", "status": "matched|weak|mismatch|unverified", "reviewed_by": "agent|none"}
  ],
  "changes": [{"action": "...", "detail": "...", "location": "...", "before": "...", "after": "...", "reason": "..."}],
  "uncertainties": [], "manual_review": [], "material_gaps": [], "errors": []
}
```

缺动态字段时保留空值并标 `partial`，不能编造内容凑齐。`success` 仅用于结构审计通过、所有论断—来源对已复核且无错误/待确认项的情形。

## 3. 编号与格式硬规则

- 范围先完整展开再映射：`[3-5]` 是 3、4、5，不是 3、5；支持 `-–—~～` 与中英文分隔符。
- 缺映射、未知 key、非正编号立即报错，不能静默沿用旧号。
- 只改确认的正文引用，排除参考文献区、 fenced/inline code、Markdown 链接和 URL。
- 同一 canonical key 全文同号；新号为 1..N 连续；连续至少 3 个写成 `[2-4]`，两个写成 `[1,2]`。
- 文末表只列正文实际引用条目且顺序一致；未引用条目保留在 `library_normalized.json`，不能悄悄丢弃。
- GB/T 7714：英文作者保留首字母，>3 位按语言用“等”或 `et al.`；页码 `--` 规范为 `-`；保留 DOI/URL 与文献类型；会议录用 proceedings/booktitle；引用日期只能来自输入，不伪造当天日期。
- APA 7：DOI 优先于普通 URL；无卷号也不能丢页码；文献表按作者/年份/题名排序；>20 位作者用前 19 位 + 省略号 + 末位。
- 目标样式由 `case.json` 的 `style/citation_style/target_style`、`task.md` 或 `resources.yaml` 中的 APA、GB/T、著者—出版年等关键词自动识别；APA 输出 author-year 正文引用与按字母序排列的无编号文献表，GB/T 输出顺序编码制。必要时用 `--style apa|gbt7714` 覆盖。

## 4. 原子工具（排障时使用）

```bash
python3 /skills/weekly-skill/scripts/citation_engine.py <子命令> -h
```

子命令：`parse-library`、`extract`、`dedup`、`verify`、`format`、`renumber`、`sync`、`make-result`。其中 `sync --manuscript M --mapping old_to_key.json --library library.json --output revised.md --bibliography refs.txt --report sync.json` 会同时生成正文与文献表，并在一致性审计失败时返回非零。

DOCX 优先使用 `python-docx`；不可用时只读解包提取并交付 Markdown，明确样式限制。PDF 用真实 `pdftotext` 文本层；无文本层或损坏时停止该分支并标缺口，不臆造版式。

## 5. 预算与失败处理

- 64 次模型请求、900 秒：先跑基线，再做语义复核；网络请求不是完成任务的必要条件。
- 字段缺失：留空并写 `material_gaps`，不编卷期页。
- DOI 无网络/解析失败：`unresolved`；论断仍为 `unverified`。
- 条目歧义/多个候选文件：保留候选项，写 `manual_review`。
- 文件损坏/格式不支持：写 `errors`，交付已完成部分；不得把 `failed` 改为 `success`。
- 每次修改后重新读文件与审计；不得仅凭脚本已启动就声称完成。

## 6. 最小示例与验证

公开示例和调用见 `examples/README_example.md`，其中输出仅为示意。维护者运行：

```bash
python3 tests/test_skill.py
```

测试覆盖范围展开、CRLF、参考文献区/代码/链接排除、缺映射失败、正文—文末同步、CSL/APA、DOCX 回读、语义二遍复核、提交资源白名单与失败结果。附近非触发请求示例：“只润色这一段语言，不处理任何引用”。

向挑战平台提交时，先用 `python3 scripts/package_skill.py --output /app/work/skill-package` 生成干净目录；`.gitignore`、`.git`、缓存和不支持的文件类型不得进入 `outputs/` 或 `results/`。
