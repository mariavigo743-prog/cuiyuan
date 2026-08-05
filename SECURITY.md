# DevAI 安全配置指南

## 环境变量

生产环境必须设置以下环境变量：

### 必需配置

```bash
# JWT 签名密钥（至少 32 字符）
# 生成方法：python -c "import secrets; print(secrets.token_urlsafe(32))"
DEVAI_JWT_SECRET=your-secret-key-here

# Qwen API Key
QWEN_API_KEY=sk-your-api-key-here

# Qwen API Base URL（可选）
QWEN_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

### 可选配置

```bash
# CORS 允许的源（逗号分隔）
# 生产环境必须设置，不要使用 *
DEVAI_CORS_ORIGINS=https://your-domain.com,https://app.your-domain.com

# API Key 哈希盐值（可选，默认内置）
DEVAI_API_KEY_SALT=your-custom-salt-here

# 日志级别
DEVAI_LOG_LEVEL=INFO  # DEBUG, INFO, WARNING, ERROR
```

## 安全建议

1. **不要在代码中硬编码密钥** - 始终使用环境变量
2. **定期轮换密钥** - 建议每 90 天更换一次
3. **使用 HTTPS** - 生产环境必须启用 TLS
4. **限制 CORS** - 只允许信任的域名
5. **启用速率限制** - 防止 API 滥用
6. **定期备份数据** - `~/.devai/` 目录

## 启动命令

### 开发环境

```bash
export DEVAI_JWT_SECRET="dev-secret-key"
export QWEN_API_KEY="sk-xxx"
python -m devai.api
```

### 生产环境

```bash
# 使用 systemd 或 Docker 管理环境变量
# 示例 Docker Compose:
docker run -d \
  -e DEVAI_JWT_SECRET="your-secret" \
  -e QWEN_API_KEY="sk-xxx" \
  -e DEVAI_CORS_ORIGINS="https://your-domain.com" \
  -p 8000:8000 \
  devai-agent
```

## 安全审计日志

所有请求都会记录以下信息：

- 请求 ID（UUID）
- 客户端 IP
- 请求方法和路径
- 响应状态码
- 请求耗时

日志位置：`~/.devai/logs/api.log`

## 数据备份

```bash
# 手动备份
cp -r ~/.devai ~/.devai.backup.$(date +%Y%m%d)

# 定时任务（每天凌晨 2 点）
0 2 * * * cp -r ~/.devai ~/.devai.backup.$(date +\%Y\%m\%d)
```
