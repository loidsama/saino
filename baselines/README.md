# Baselines

该目录用于保存真实模型 API 条件下生成的对照产物：

- `prompts/direct_doubao_prompt.txt`
  用于在外部平台复现实验时保持相同用户 prompt。
- `outputs/*_legacy.json`
  旧链路（`LegacySainoAgent`）在真实 API 下的输出结果。
- `outputs/*_optimized.json`
  当前 LangGraph 多阶段链路（`SainoAgent`）在真实 API 下的输出结果。
- `outputs/direct_doubao_template.json`
  外部平台基线模板，可与 `scripts/run_eval.py` 一起做对比。

由于命令行脚本在独立 Python 进程中运行，执行需要调用真实模型的 CLI 脚本（如 `--mode legacy` 或 `--with-llm-judge`）时，请按根目录 [README.md](../README.md#部署模式选择ui-与-env) 显式启用 `LLM_CONFIG_MODE=env` 并注入模型环境变量：

```powershell
.\.venv\Scripts\python -m scripts.run_baseline --company-code 002555 --query "请生成企业体检报告" --mode legacy
.\.venv\Scripts\python -m scripts.run_baseline --company-code 002555 --query "请生成企业体检报告" --mode optimized
```

规则评测与可选 LLM Judge：

```powershell
.\.venv\Scripts\python -m scripts.run_eval `
  --baseline baselines/outputs/002555_legacy.json `
  --candidate baselines/outputs/002555_optimized.json `
  --output experiments/results/002555_eval.json
```
