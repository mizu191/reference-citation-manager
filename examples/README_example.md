# 最小调用示例

以下是可运行的公开示例，不是官方固定案例，也不是预制正式答案。示例文献库故意包含同一 Vaswani 论文的正式版/预印本重复条目。

## 输入

- `example_case.json`：案例标识与输出契约。
- `example_manuscript.md`：含数字引用的中文示例稿。
- `example_library.bib`：含重复 DOI 的 BibTeX 文献库。

## 第一次运行：生成真实基线产物

在仓库根目录执行：

```bash
python3 scripts/run_case.py \
  --case examples/example_case.json \
  --manuscript examples/example_manuscript.md \
  --library examples/example_library.bib \
  --work ./example_work --output ./example_output
```

此时 `status=partial` 是预期行为：结构整理已完成，但论断—来源语义关系仍需复核。由于示例稿件没有原始编号文献区，脚本会明确提示旧号映射需要人工确认，而不是假装映射可靠。

## 第二次运行：应用复核决定

阅读 `example_output/review_queue.json`，按 `SKILL.md` 中的 schema 创建 `example_work/semantic_decisions.json`，然后：

```bash
python3 scripts/run_case.py \
  --case examples/example_case.json \
  --manuscript examples/example_manuscript.md \
  --library examples/example_library.bib \
  --work ./example_work --output ./example_output \
  --decisions ./example_work/semantic_decisions.json
```

`example_result.json` 仅展示结果接口的示意形状。实际字段值和文件内容以真实运行输出为准。

## 原子命令示例

```bash
python3 scripts/citation_engine.py parse-library \
  --input examples/example_library.bib --output /tmp/library.json
python3 scripts/citation_engine.py dedup \
  --input /tmp/library.json --output /tmp/dedup.json --report /tmp/dedup_report.json
python3 scripts/citation_engine.py format \
  --input /tmp/dedup.json --style gbt7714 --output /tmp/references.txt
```

去重结果应记录 Vaswani 两条目因规范化 DOI 相同而自动合并；若只有题名相似而作者/年份冲突，则只标记待复核，不自动合并。
