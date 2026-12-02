---
name: git-classified-commit
description: Classified Git commit and push with pre-commit validation. Use when the user asks to commit changes, submit changes, or commit and push with category breakdown. Do not use when all changes belong to one type or when only untracked files need attention.
---

# 分类提交与推送（AutoLayoutOffline）

每次用户说「提交修改」「提交并推送」「分类提交」时触发。按以下步骤走，缺一步都不允许 commit。

## 1. 状态检查 —— 只看 tracked 文件

```
git status --short --untracked-files=no
```

未跟踪文件（`work/` 调试脚本、`src/build/`、`src/dist/`、截图、临时 txt、`.trae/attachments/`）一律不纳入提交。除非用户明确点名要提交某个未跟踪文件，否则忽略。

## 2. 改动理解

```
git diff --stat
git diff -- <具体文件>
```

看清楚每个文件改动本质：
- 是单一类别（fix / feat / perf / docs / test）还是跨多个类别。
- 同一文件跨类别时，用 `git add -p <file>` 交互式拆分，PowerShell 下用管道喂入 `y/n` 序列，确保只有对应 hunk 被暂存。
- **禁止 `git add -A` 或目录级 add**，必须逐文件显式 `git add`。

## 3. 分类标准

| 类型 | 何时用 |
|------|--------|
| `fix` | 修 bug、修复正确性问题（图稿重叠、越界、变形、统计口径错等） |
| `feat` | 新功能、UI 入口、新 API |
| `perf` | 搜索预算、试排策略、算法路径调整，结果用布/利用率变化 |
| `docs` | CHANGELOG、使用说明、注释补全 |
| `test` | 测试脚本补充/更新 |

同一类型关联的多个文件可以合并成一个 commit；不同类型拆成多个 commit，先 fix、再 feat/perf、最后 docs/test。

## 4. 提交前验证（必须全通过）

```
python -m py_compile <改过的 .py 文件...>
```

本仓库存在的验证脚本，改动影响到的都要跑：
```
python work/test_packer.py              # 排版 benchmark
python work/test_constraint_packing.py  # 邻域 CP-SAT 约束测试
python src/main.py --selftest           # 入口自检
```

验证不过不许 commit。失败时先修、再跑，直到全绿。

## 5. 提交

commit message 格式：

```
git add <file1> <file2>
git commit -m "type: 简短中文说明" -m "正文第1段：根因或背景" -m "正文第2段：改了什么" -m "正文第3段：验证结果"
```

正文必须包含：
- **根因/问题背景**：为什么要改，改之前坏在哪。
- **改动点**：具体做了哪些调整，关键参数或口径变更要写数字。
- **验证结果**：跑了什么、结果如何（回归了多少、提升了多少、有什么已知限制）。

PowerShell 下用逐行 `-m`，不要用 bash heredoc 或反引号转义。

## 6. 推送

```
git push origin main
```

push 失败（远端领先）：`git pull --rebase origin main` 再 push，不要直接 merge。

推送后验证：
```
git log --oneline -5
```

## 7. 汇报

给用户一张表：commit hash（短 hash 即可）/ 类型 / 内容。如果有需要用户关注的重要说明（根因、回归风险、待跟进点、已知限制），单独列出。最后说工作区状态（是否还有未提交改动）。

## 禁止事项

- 禁止 `git add -A`、目录级 `git add`，只能逐文件显式 add。
- 禁止跳过 py_compile 和存在的验证脚本直接 commit。
- 禁止把 `work/` 调试脚本、构建产物、截图、临时文件纳入提交。
- 禁止在 commit message 正文写无关的个人注释或 debug printf 残留。
- 禁止 amend 已经 push 的 commit；需要修正就新建一个 commit。
