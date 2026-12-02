# pairwise-batch-export-naming

## 领域

应用开发

## 主题

批量导出命名与清理

## 说明

命名按唯一后缀、失败按逐项回报、取消按清理残留。

## 缺陷与修复映射

| 原始缺陷 | 修复入口 | 修复方式 |
| --- | --- | --- |
| 两次导出同名文件互相覆盖，只拿到一半 | `bex_unique_suffix` | 命名按唯一后缀：冲突时追加 `-1`、`-2` 后缀，不再覆盖 |
| 单张失败其余继续写盘，却提示全部成功 | `bex_item_result` / `summarize_results` | 失败按逐项回报：逐项记录 `ok/error`，仅 `failed == 0` 才算全部成功 |
| 标题含 `/`、`:` 被系统拒绝，整批中断 | `bex_illegal_replace` | 路径按非法字符替换：写盘前统一替换 `\\ / : * ? " < > |` 及控制字符，兼容 Windows 保留名 |
| 固定序号预占空文件，取消后残留 | `BatchExporter` / `bex_placeholder_commit` | 占位按提交时创建：暂存只在内存，`commit` 时先写 `.part` 再原子改名 |
| 中途取消残留空/半成品文件 | `bex_cancel_cleanup` / `BatchExporter.cancel` | 取消按清理残留：只清本次登记的成品与 `.part`，越界路径拒绝删除 |
| 打开文件夹路径带空格被截断 | `bex_open_escape` / `open_folder` | 打开按参数转义：返回 argv 数组，`subprocess.run(..., shell=False)` 整体传参 |

端到端流水线：`load_batchexport → validate_batchexport → build_batchexport →
render_batchexport → BatchExporter.commit → metrics/audit`，
审计事件可经 `replay_batchexport` 重放，`determinism_batchexport` 校验命名确定性。

## 目录

- `ai/__init__.py`
- `ai/batchexport.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_batchexport.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
