---
name: git-workflow
description: Git 工作流自动化与最佳实践，涵盖分支策略、Conventional Commits 规范、PR 模板、rebase vs merge 决策、冲突解决等
version: 1.0.0
category: software-development
tags: [git, workflow, conventional-commits, 分支管理, CI/CD]
related_skills: [code-review]
metadata:
  hermes:
    tags: [git, workflow, conventional-commits, 分支管理, CI/CD]
---

# Git 工作流 (Git Workflow)

## When to Use

当你需要规范化团队 Git 协作流程时使用此技能。适用于：建立分支策略、编写提交信息、处理合并冲突、搭建 CI/CD 流水线中的版本管理。

## Instructions

### 1. 分支策略

推荐 **Trunk-Based Development**（中小团队）或 **Git Flow 简化版**（有固定发版周期的大型项目）。

```
main (生产分支)
  ├── develop (开发主线，小团队可选)
  ├── feature/xxx (功能分支，从 main 拉出)
  ├── fix/xxx    (修复分支，从 main 拉出)
  ├── hotfix/xxx (紧急修复，从 main 拉出)
  └── release/x.y.z (发布分支，大型项目使用)
```

**规则：**

| 规则 | 说明 |
|------|------|
| main 永远可部署 | 合并到 main 前必须通过 CI 全部检查 |
| 功能分支存活 < 3 天 | 超过 3 天的长分支尽早拆分为增量 PR |
| 分支命名 | `feature/` `fix/` `hotfix/` `chore/` `docs/` `refactor/` 前缀 + 简短描述，如 `feature/user-login-otp` |
| 删除合并后的分支 | 本地 `git branch -d`，远程在 PR 合并时勾选自动删除 |

### 2. Conventional Commits（约定式提交）

提交信息格式：

```
<type>(<scope>): <subject>

<body>

<footer>
```

**type 枚举：**

| type | 用途 | 示例 |
|------|------|------|
| `feat` | 新功能 | `feat(auth): 增加手机验证码登录` |
| `fix` | Bug 修复 | `fix(order): 修复订单金额精度丢失` |
| `docs` | 文档变更 | `docs(api): 更新支付接口文档` |
| `style` | 代码格式（不影响逻辑） | `style: 统一缩进为 4 空格` |
| `refactor` | 重构（非新功能非修复） | `refactor(user): 提取用户校验逻辑` |
| `perf` | 性能优化 | `perf(query): 添加订单列表联合索引` |
| `test` | 测试相关 | `test(order): 补充退款流程集成测试` |
| `chore` | 构建/工具/依赖 | `chore(deps): 升级 Django 至 4.2 LTS` |
| `ci` | CI/CD 变更 | `ci: 添加代码扫描步骤` |

**强制规则：**
- subject 使用中文或英文均可，但团队内需统一
- subject 不以句号结尾，不超过 72 字符
- body 解释 **为什么** 这样改，而非重复代码差异
- footer 中关联 issue：`Closes #123` 或 `Refs: #456`
- 破坏性变更在 footer 加 `BREAKING CHANGE: 描述`

提交前检查（推荐配置 commitlint + husky）：

```bash
# .commitlintrc.js
module.exports = {
  extends: ['@commitlint/config-conventional'],
  rules: {
    'type-enum': [2, 'always', [
      'feat', 'fix', 'docs', 'style', 'refactor',
      'perf', 'test', 'chore', 'ci', 'revert'
    ]],
    'subject-max-length': [2, 'always', 72],
  }
};
```

### 3. PR 描述模板

在仓库根目录创建 `.github/PULL_REQUEST_TEMPLATE.md`：

```markdown
## 变更概述
<!-- 简要描述本次 PR 做了什么 -->

## 关联 Issue
Closes #

## 变更类型
- [ ] 新功能 (feat)
- [ ] Bug 修复 (fix)
- [ ] 重构 (refactor)
- [ ] 性能优化 (perf)
- [ ] 文档 (docs)
- [ ] 其他

## 测试计划
<!-- 如何验证本次变更 -->

- [ ] 单元测试通过
- [ ] 集成测试通过
- [ ] 手动测试步骤：

## 检查清单
- [ ] 代码已自审
- [ ] 无硬编码密钥/Token
- [ ] 数据库变更已包含迁移文件
- [ ] API 变更已更新文档
- [ ] 破坏性变更已标注

## 截图/日志（可选）
```

### 4. Rebase vs Merge

**决策树：**

```
是否在共享分支上？
├── 是 (main/develop) → 使用 git merge（保留历史完整性）
└── 否 (个人 feature 分支)
    ├── PR 要合并到 main → 使用 git rebase main（保持线性历史）
    └── 多人协作的 feature 分支 → 使用 git merge（避免 force push 冲突）
```

**Rebase 最佳实践：**

```bash
# 将 feature 分支变基到最新 main
git checkout feature/xxx
git fetch origin main
git rebase origin/main

# 交互式合并提交（squash/fixup）
git rebase -i HEAD~5

# 解决冲突后继续
git add .
git rebase --continue

# 变基后强制推送（仅限个人分支！）
git push --force-with-lease
```

**黄金规则：永远不要 rebase 已经推送过的共享分支。**

### 5. 冲突解决流程

```bash
# 1. 获取最新代码
git fetch origin

# 2. 发起合并
git merge origin/main

# 3. 查看冲突文件
git status
git diff --name-only --diff-filter=U

# 4. VS Code 三路合并（推荐）
# 打开冲突文件，点击 "Accept Current" / "Accept Incoming" / "Accept Both"
# 或使用命令行 mergetool:
git mergetool -t vscode

# 5. 手动解决所有 <<<<<< 标记后
git add <resolved_files>
git commit -m "merge: 解决与 main 分支的冲突"

# 6. 验证
git diff origin/main...HEAD  # 确认最终差异
```

**避免冲突的策略：**
- 频繁从 main 同步（每天至少一次）
- 功能拆分粒度要小，大功能分批合并
- 与同事沟通改动的文件范围，避免「撞车」
- 自动化代码格式化（prettier/black/ruff）统一风格

## Examples

### 示例 1：修复生产 Bug 的完整流程

```bash
# 从 main 拉出 hotfix 分支
git checkout main
git pull origin main
git checkout -b hotfix/order-duplicate-payment

# 修复代码...
# 提交（遵循 Conventional Commits）
git add src/order.py tests/test_order.py
git commit -m "fix(order): 修复重复支付回调导致的重复扣款

在支付回调处理中增加幂等校验，基于 out_trade_no 去重。
若订单状态已完成则直接返回成功，避免重复更新余额。

Closes #2048"

# 推送并创建 PR
git push origin hotfix/order-duplicate-payment

# 通过 CI 和 CR 后合并到 main
# 在 GitHub/GitLab 上点击 Merge（选择 Squash and merge 或 Rebase and merge）
```

### 示例 2：整理凌乱的提交历史

```bash
# 合并前检查提交历史
git log --oneline main..HEAD

# 发现 10 个杂乱提交，执行交互式 rebase
git rebase -i main

# 在编辑器中：
# pick abc1234 feat(api): 完成用户接口骨架
# fixup def5678 WIP: 修复拼写
# fixup ghi9012 临时保存
# squash jkl3456 补充测试（合并到第一个 commit）
# reword mno7890 优化错误消息 ← 改提交信息

# 整理后的历史干净清晰，再 push
git push --force-with-lease
```
