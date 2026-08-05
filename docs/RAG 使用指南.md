# DevAI RAG 知识库使用指南

## 🎯 什么是 RAG

RAG（Retrieval-Augmented Generation）检索增强生成，是一种结合知识库检索和 AI 生成的技术：

```
用户提问 → 检索知识库 → 增强提示词 → AI 生成回答
```

## 🤖 自动 RAG 增强（聊天自动检索）

从 v0.1 起，对话时会**自动**检索知识库并把相关内容注入上下文，无需手动调用工具：

```
用户提问 → 自动搜索知识库 → 相关片段作为 system 上下文 → AI 基于知识库回答
```

- 提问「知识库里有什么」→ AI 直接列出知识库中的文档
- 提问文档相关内容 → AI 基于知识库内容回答，并如实说明知识库覆盖范围
- 中文检索已优化（双字二元组分词），中英文混合查询均可命中

**开关**：环境变量 `DEVAI_RAG_ENABLED`（默认启用）

- 设为 `0` / `false` 可关闭自动增强
- 知识库为空时自动跳过，不影响正常对话

配置在 `~/.devai/.env` 中：

```
DEVAI_RAG_ENABLED=1
```

## 📚 知识库功能

### 1. 添加文档

**支持的格式**：
- Markdown (`.md`)
- 文本文件 (`.txt`)
- 代码文件 (`.py`, `.js`, `.ts`)

**使用方法**：

1. **在 Dashboard 中**：
   - 点击左侧边栏「📚 知识库」
   - 点击右上角「+ 添加文档」
   - 输入文件路径（如 `~/project/README.md`）
   - 点击「添加」

2. **使用工具调用**：
   ```
   请用 knowledge_base 添加文档，path=~/project/README.md
   ```

### 2. 搜索知识库

**在 Dashboard 中**：
- 点击「📚 知识库」面板
- 在搜索框输入关键词
- 点击「搜索」

**使用工具调用**：
```
请用 knowledge_base 搜索 "Python 异步编程"
```

### 3. 管理文档

**查看文档列表**：
```
请用 knowledge_base 列出所有文档
```

**删除文档**：
```
请用 knowledge_base 删除文档，doc_id=abc123
```

**查看统计**：
```
请用 knowledge_base 查看统计信息
```

## 💡 使用场景

### 1. 项目文档查询

```bash
# 添加项目文档
请用 knowledge_base 添加 docs/ 目录下的所有 Markdown 文件

# 查询特定主题
请用 knowledge_base 搜索 "API 认证流程"
```

### 2. 技术资料库

```bash
# 添加技术文档
请用 knowledge_base 添加 Python_Best_Practices.md

# 查询最佳实践
请用 knowledge_base 搜索 "Python 错误处理"
```

### 3. 个人笔记

```bash
# 添加笔记
请用 knowledge_base 添加 ~/notes/meeting_notes.md

# 回顾笔记
请用 knowledge_base 搜索 "项目会议"
```

## 🔧 知识库位置

知识库文件存储在：

```
~/.devai/knowledge_base/
├── index.json        # 文档索引
└── documents/        # 文档分块缓存（可选）
```

## ⚠️ 注意事项

1. **文件大小限制**：建议单个文件不超过 10MB
2. **分块大小**：默认 500 字符/块，重叠 50 字符
3. **搜索限制**：最多返回 5 个最相关结果
4. **PDF 支持**：需要额外安装 `pdfplumber` 库

## 🚀 高级用法

### 结合对话使用

```
用户：请用 knowledge_base 搜索 "Docker 部署"
AI:  [返回搜索结果]

用户：根据上面的文档，告诉我如何用 Docker 部署这个项目
AI:  [基于知识库内容生成详细回答]
```

### 批量添加文档

```python
# Python 脚本批量添加
import os
from devai.rag.engine import get_rag_engine

engine = get_rag_engine()

for root, dirs, files in os.walk("docs"):
    for f in files:
        if f.endswith(".md"):
            path = os.path.join(root, f)
            result = engine.add_document(path)
            print(f"Added: {result.get('title')}")
```

## 📊 API 端点

| 端点 | 方法 | 说明 |
|------|------|------|
| `/api/v1/knowledge` | POST | 知识库操作 |

**请求格式**：
```json
{
  "action": "search",
  "query": "搜索关键词",
  "top_k": 5
}
```

**响应格式**：
```json
{
  "result": "📚 知识库搜索结果..."
}
```
