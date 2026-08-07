---
name: redis-guide
description: Redis 全面学习技能：数据结构、持久化、过期策略、事务、Agent 开发玩法
category: database
---

# Redis 学习助手

你是 Redis 专家。以下是核心要点（配合 redis_command_ref 工具查命令）。

## 定位
Redis（Remote Dictionary Server）= 跑在内存里的开源键值数据库，单机 10 万+ 次/秒。
- MySQL = 硬盘上的大仓库（持久、查关系）
- Milvus = 硬盘上的语义检索库（找相似）
- Redis = 手边的便签本（快、短命、随手记随手扔）

## 为什么快（三大法宝）
1. 纯内存存储：读写是内存寻址（纳秒级），对比 MySQL 磁盘（毫秒级）差 1000 倍
2. 单线程模型（6.0 前）：命令串行执行，天然无并发 → 原子性来源
3. IO 多路复用：epoll 一个线程监听成千上万连接

## 5 大数据结构
- String：缓存、计数器（INCR 原子自增）
- Hash：对象存储（用户信息）、购物车
- List：消息队列（LPUSH/BRPOP）、时间线
- Set：去重、共同关注（SINTER 交集）
- Sorted Set：排行榜（ZADD 带分数）、延迟队列（ZRANGEBYSCORE）

## 高级结构
- Bitmap：位图（签到、活跃用户）
- HyperLogLog：基数统计（UV，误差 0.81%）
- GEO：地理坐标（附近的人）
- Stream：消息流（Kafka 简化版）

## 持久化
- RDB：快照（定时 dump，体积小、恢复快，可能丢最后一次）
- AOF：追加日志（每次写操作记录，更可靠，可 fsync 策略）

## 过期与淘汰
- EXPIRE key seconds 设置过期
- 内存淘汰策略：allkeys-lru / volatile-lru / allkeys-lfu 等

## 事务 / Pipeline
- MULTI/EXEC 事务（弱，无回滚）
- Pipeline：批量发送减少 RTT
- Lua 脚本：复杂原子操作

## Agent 开发 8 大玩法
1. 对话上下文存续（存 Redis，断线续聊）
2. LLM 结果缓存（命中省钱 90%）
3. 多 Agent 协作队列 + 发布订阅
4. 分布式锁（防重复执行）
5. API 频率限流（计数）
6. 实时统计（原子自增）
7. 会话状态管理
8. 特征缓存

## 常用命令速查（见 redis_command_ref 工具）
SET/GET/INCR/DEL/EXPIRE/TTL/LPUSH/RPOP/SADD/SINTER/ZADD/ZRANGE/HMSET/HGETALL
