---
name: sql-optimize
description: SQL 查询优化实战指南，涵盖 EXPLAIN 分析、索引策略、反模式识别、PostgreSQL/MySQL 特性利用、查询重写技巧
version: 1.0.0
category: data-science
tags: [sql, optimization, postgresql, mysql, index, explain, 查询优化]
related_skills: [code-review]
metadata:
  hermes:
    tags: [sql, optimization, postgresql, mysql, index, explain, 查询优化]
---

# SQL 优化指南 (SQL Optimize)

## When to Use

当 SQL 查询耗时过长、数据库 CPU 飙升、或慢查询日志中出现新记录时使用此技能。适用于：查询调优、索引设计、慢查询诊断、数据模型优化。

## Instructions

### 1. EXPLAIN 分析——你的第一诊断工具

```sql
-- PostgreSQL: EXPLAIN ANALYZE 实际执行并给出真实耗时
EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)
SELECT o.id, o.total, u.name
FROM orders o
JOIN users u ON o.user_id = u.id
WHERE o.created_at >= '2025-01-01'
  AND o.status = 'paid'
ORDER BY o.created_at DESC
LIMIT 50;
```

**EXPLAIN 输出关键指标：**

| 指标 | 说明 | 预警阈值 |
|------|------|----------|
| `Seq Scan` | 全表扫描 | 表 > 10 万行即关注 |
| `Index Scan` / `Bitmap Index Scan` | 索引扫描 | 优先 Index Scan |
| `cost` | 启动代价..总代价 | 总代价 > 10000 分析 |
| `actual time` | 实际耗时 (ms) | 单行 > 1ms 关注 |
| `rows` vs `actual rows` | 预估行数 vs 实际行数 | 偏差 > 10x → 统计信息过期 |
| `shared hit` | 缓存命中块数 | hit/read 比例越高越好 |
| `shared read` | 磁盘读取块数 | read 高 → 增加内存或优化查询 |

```sql
-- MySQL 版本
EXPLAIN FORMAT=JSON
SELECT ...  -- 同上

-- 关注 type 列（访问类型，从优到劣）：
-- system > const > eq_ref > ref > range > index > ALL
-- 出现 ALL 则说明全表扫描
```

**统计信息维护：**

```sql
-- PostgreSQL
ANALYZE orders;                     -- 单表
VACUUM ANALYZE;                     -- 全库

-- MySQL
ANALYZE TABLE orders;
OPTIMIZE TABLE orders;              -- 回收碎片 + 更新统计
```

### 2. 索引策略

```sql
-- 单列索引：WHERE、JOIN、ORDER BY 中频繁出现的列
CREATE INDEX idx_orders_user_id ON orders(user_id);
CREATE INDEX idx_orders_status ON orders(status);

-- 复合索引：多条件同时查询。列顺序是关键！
-- 规则：等值查询列在前，范围查询列在后，排序/分组列在后
-- WHERE status = 'paid' AND created_at >= '2025-01-01' ORDER BY created_at DESC
CREATE INDEX idx_orders_status_created ON orders(status, created_at DESC);
--              等值 ↑            范围+排序 ↑

-- 覆盖索引：索引包含查询所需的所有列，避免回表
CREATE INDEX idx_orders_cover ON orders(user_id, status, created_at)
  INCLUDE (total);  -- PostgreSQL INCLUDE 列不参与搜索但参与返回

-- 部分索引：仅索引满足条件的数据子集
CREATE INDEX idx_orders_unpaid ON orders(created_at)
  WHERE status IN ('pending', 'processing');

-- 全文搜索索引
-- PostgreSQL
CREATE INDEX idx_products_fts ON products
  USING GIN(to_tsvector('chinese', name || ' ' || description));
-- MySQL
ALTER TABLE products ADD FULLTEXT idx_products_fts(name, description);
```

**索引设计检查清单：**

- [ ] WHERE 子句中的列是否有索引？（高选择性列优先）
- [ ] JOIN 条件的两个列是否都有索引？
- [ ] ORDER BY 列是否在索引中（避免 filesort）？
- [ ] 复合索引的列顺序是否匹配查询模式（等值 → 范围 → 排序）？
- [ ] 索引是否过多？（每个 INSERT/UPDATE 都要维护。单表索引 ≤ 5-8 个）
- [ ] 是否有未使用的索引？（`SELECT * FROM pg_stat_user_indexes WHERE idx_scan = 0`）

### 3. 常见反模式及重写

**反模式 1：函数包裹索引列**

```sql
-- 慢！索引失效
SELECT * FROM orders WHERE DATE(created_at) = '2025-06-01';
SELECT * FROM users WHERE LOWER(email) = 'test@example.com';

-- 快！使用范围查询或表达式索引
SELECT * FROM orders
  WHERE created_at >= '2025-06-01' AND created_at < '2025-06-02';

-- PostgreSQL 表达式索引
CREATE INDEX idx_users_email_lower ON users(LOWER(email));
```

**反模式 2：SELECT * + 多余 JOIN**

```sql
-- 慢！JOIN 了不需要的表，返回了不需要的列
SELECT * FROM orders o
JOIN users u ON o.user_id = u.id
JOIN user_profiles p ON u.id = p.user_id
WHERE o.status = 'paid';

-- 快！只取需要的列，砍掉无用的 JOIN
SELECT o.id, o.total, o.created_at FROM orders o
WHERE o.status = 'paid';
```

**反模式 3：WHERE 条件中的 OR**

```sql
-- 慢！OR 导致索引使用效率低
SELECT * FROM orders WHERE user_id = 1 OR status = 'refunded';

-- 快！UNION ALL 让每条都能用索引
SELECT * FROM orders WHERE user_id = 1
UNION ALL
SELECT * FROM orders WHERE status = 'refunded' AND user_id != 1;
```

**反模式 4：大偏移量分页**

```sql
-- 慢！OFFSET 100000 也要扫描前 10 万行
SELECT * FROM orders ORDER BY id LIMIT 20 OFFSET 100000;

-- 快！游标分页（Keyset Pagination）
SELECT * FROM orders WHERE id > 100000 ORDER BY id LIMIT 20;
-- 前端传 last_id 而非 page 参数
```

**反模式 5：循环中的逐条 SQL**

```python
# 慢！1000 次数据库往返
for user_id in user_ids:
    db.execute("SELECT * FROM users WHERE id = %s", (user_id,))

# 快！1 次数据库往返
db.execute("SELECT * FROM users WHERE id = ANY(%s)", (user_ids,))
```

**反模式 6：隐式类型转换**

```sql
-- 慢！varchar 列被隐式转为 int，索引失效
SELECT * FROM orders WHERE order_no = 12345;  -- order_no 是 varchar
-- 快！保持一致的类型
SELECT * FROM orders WHERE order_no = '12345';
```

### 4. PostgreSQL 专项

```sql
-- 并行查询：大表扫描自动并行
SET max_parallel_workers_per_gather = 4;
-- 确认是否使用并行：EXPLAIN 中看到 Gather + Parallel Seq Scan

-- 物化视图：预计算结果
CREATE MATERIALIZED VIEW mv_daily_sales AS
SELECT date(created_at) AS day,
       COUNT(*) AS order_count,
       SUM(total) AS revenue
FROM orders
WHERE status = 'paid'
GROUP BY date(created_at);

CREATE UNIQUE INDEX ON mv_daily_sales(day);
REFRESH MATERIALIZED VIEW CONCURRENTLY mv_daily_sales;  -- 不锁表刷新

-- 表分区：大表按时间分区
CREATE TABLE orders (
    id BIGSERIAL,
    created_at TIMESTAMPTZ NOT NULL,
    ...
) PARTITION BY RANGE(created_at);

CREATE TABLE orders_2025_q1 PARTITION OF orders
  FOR VALUES FROM ('2025-01-01') TO ('2025-04-01');
```

### 5. MySQL 专项

```sql
-- 慢查询日志配置
SET GLOBAL slow_query_log = ON;
SET GLOBAL long_query_time = 1;       -- 超过 1 秒记录
SET GLOBAL log_queries_not_using_indexes = ON;

-- pt-query-digest 分析（Percona Toolkit）
-- pt-query-digest /var/log/mysql/slow.log

-- InnoDB 缓冲池命中率
SHOW STATUS LIKE 'Innodb_buffer_pool_read%';
-- Innodb_buffer_pool_read_requests / (reads + read_requests) > 99%

-- 字符集注意事项
-- 表使用 utf8mb4 而非 utf8（utf8 不支持 emoji 和部分中文字符）
ALTER TABLE users CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

## Examples

### 示例：电商订单列表慢查询优化全过程

原始查询（耗时 8.5s）：

```sql
SELECT o.id, o.order_no, o.total, u.name, u.phone,
       COUNT(oi.id) AS item_count
FROM orders o
LEFT JOIN users u ON o.user_id = u.id
LEFT JOIN order_items oi ON o.id = oi.order_id
WHERE DATE(o.created_at) BETWEEN '2025-06-01' AND '2025-06-30'
  AND o.status IN ('paid', 'shipped', 'completed')
GROUP BY o.id, u.name, u.phone
ORDER BY o.created_at DESC
LIMIT 20;
```

诊断步骤：

```
1. EXPLAIN ANALYZE 发现：
   - orders 表 Seq Scan，扫描 200 万行
   - DATE() 函数导致索引失效
   - GROUP BY 后 Sort，产生临时表

2. 问题定位：
   a. DATE(o.created_at) 无法使用索引
   b. status 列无索引
   c. GROUP BY 列缺少索引
   d. LEFT JOIN order_items 后 GROUP BY，行膨胀

3. 优化方案：
```

```sql
-- 新建复合索引
CREATE INDEX idx_orders_list ON orders(created_at DESC, status)
  INCLUDE (id, order_no, total, user_id);

-- 重写查询
SELECT o.id, o.order_no, o.total, u.name, u.phone,
       (SELECT COUNT(*) FROM order_items oi WHERE oi.order_id = o.id) AS item_count
FROM orders o
JOIN users u ON o.user_id = u.id
WHERE o.created_at >= '2025-06-01 00:00:00'
  AND o.created_at < '2025-07-01 00:00:00'
  AND o.status IN ('paid', 'shipped', 'completed')
ORDER BY o.created_at DESC
LIMIT 20;

-- 结果：8.5s → 12ms（700x 提升）
-- 关键改动：
-- 1. DATE() → 范围比较，索引可用
-- 2. COUNT 子查询替代 LEFT JOIN + GROUP BY
-- 3. 覆盖索引避免回表
```
