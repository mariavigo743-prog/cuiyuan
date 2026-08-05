# DevAI 网络搜索功能

DevAI 现在支持实时网络搜索功能，可以获取最新的互联网信息。

## 功能说明

网络搜索工具支持两种后端：

### 1. DuckDuckGo（默认，免费）

- ✅ 无需 API Key
- ✅ 完全免费
- ⚠️ 结果数量有限（约 10-20 条）
- ⚠️ 可能被限流

### 2. SerpApi（可选，需要 API Key）

- ✅ 搜索结果更精准
- ✅ 支持 Google 搜索
- ✅ 可配置时间范围
- ⚠️ 需要 API Key（有免费额度）

## 配置方法

### 使用 DuckDuckGo（默认）

无需任何配置，直接使用。

### 使用 SerpApi

1. 注册 SerpApi：https://serpapi.com/
2. 获取 API Key
3. 设置环境变量：

```bash
# Linux/macOS
export SERPAPI_API_KEY=your-api-key-here

# Windows PowerShell
$env:SERPAPI_API_KEY="your-api-key-here"

# 添加到 ~/.devai/.env 文件
SERPAPI_API_KEY=your-api-key-here
```

## 使用方法

### 在对话中使用

直接在对话中要求搜索，例如：

```
帮我搜索一下最新的 Python 3.13 新特性
```

```
搜索一下 React 19 的发布信息
```

```
查找关于 AI 安全的最新研究论文
```

### 工具参数

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `query` | string | ✅ | 搜索关键词 |
| `num_results` | integer | ❌ | 返回结果数量（默认 5，最大 10） |
| `time_range` | string | ❌ | 时间范围：`d`=天内，`w`=周内，`m`=月内，`y`=年内 |

### 高级搜索语法

支持搜索引擎高级语法：

```
site:github.com Python 教程          # 只搜索特定网站
filetype:pdf 机器学习                # 只搜索 PDF 文件
"精确匹配" 关键词                    # 精确匹配短语
AI 安全 -广告                        # 排除特定词汇
```

## 搜索结果格式

```json
{
  "success": true,
  "query": "Python 3.13 新特性",
  "results": [
    {
      "title": "Python 3.13 发布说明",
      "url": "https://docs.python.org/3.13/whatsnew/3.13.html",
      "snippet": "Python 3.13 引入了以下新特性...",
      "position": 1
    }
  ],
  "total": 5,
  "source": "duckduckgo"
}
```

## 注意事项

1. **网络依赖**：需要互联网连接
2. **速率限制**：频繁搜索可能被搜索引擎限流
3. **隐私**：搜索查询会发送到搜索引擎
4. **结果时效**：搜索结果是实时的，但可能被搜索引擎缓存

## 故障排查

### 问题：搜索返回空结果

**解决：**
- 尝试调整搜索关键词
- 检查网络连接
- 如果使用 DuckDuckGo，可能被临时限流，稍后重试

### 问题：搜索超时

**解决：**
- 检查网络连接
- 增加超时时间（默认 30 秒）
- 考虑使用 SerpApi 获得更稳定的服务

### 问题：想切换到 SerpApi

**解决：**
```bash
export SERPAPI_API_KEY=your-key
# 重启 DevAI
```

系统会自动检测到 `SERPAPI_API_KEY` 环境变量并使用 SerpApi。

## API 参考

### 工具名称
`web_search`

### 工具集
`web`

### 描述
实时网络搜索工具。用于获取最新信息、新闻、研究论文、产品评论等。
