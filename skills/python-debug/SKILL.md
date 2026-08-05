---
name: python-debug
description: Python 调试全流程指南，涵盖 pdb/ipdb 调试器使用、logging 最佳实践、traceback 分析、常见错误诊断、cProfile 性能剖析
version: 1.0.0
category: software-development
tags: [python, debug, pdb, logging, profiling, traceback]
related_skills: [code-review]
metadata:
  hermes:
    tags: [python, debug, pdb, logging, profiling, traceback]
---

# Python 调试指南 (Python Debug)

## When to Use

当 Python 程序出现异常、行为不符合预期、或性能异常时使用此技能。涵盖从快速诊断到深度剖析的完整工具链。

## Instructions

### 1. pdb — 交互式调试器

**最常用的 10 个命令：**

| 命令 | 简写 | 说明 |
|------|------|------|
| `breakpoint()` | — | Python 3.7+ 内置，替代 `pdb.set_trace()` |
| `list` | `l` | 显示当前位置源码 |
| `next` | `n` | 执行下一行，不进入函数内部 |
| `step` | `s` | 进入函数内部 |
| `continue` | `c` | 继续执行直到下一个断点 |
| `where` | `w` | 打印完整调用栈 |
| `print(var)` | `p var` | 打印变量值 |
| `pp vars(obj)` | — | 美化打印对象属性 |
| `args` | `a` | 打印当前函数的参数 |
| `return` | `r` | 执行到当前函数返回 |
| `until <行号>` | `unt` | 执行到指定行（跳出循环） |
| `!<statement>` | — | 执行任意 Python 语句 |

**实战用法：**

```python
def process_order(order_id):
    items = fetch_order_items(order_id)
    total = sum(i.price * i.quantity for i in items)

    # 条件断点：仅在异常值时触发
    if total < 0:
        breakpoint()  # 在这里停下

    # 异常事后剖析
    try:
        apply_discount(total, order_id)
    except ValueError:
        import pdb; pdb.post_mortem()  # 进入崩溃现场
```

```bash
# 命令行启动调试
python -m pdb script.py

# 在 pytest 中使用
pytest --pdb          # 首个失败时进入调试器
pytest --trace        # 逐步跟踪每个测试
pytest -x --pdb       # 首次失败就进入，不继续后续测试
```

**ipdb 增强（推荐安装 `pip install ipdb`）：** 提供语法高亮和 Tab 补全，用法与 pdb 完全兼容，替换 `import ipdb; ipdb.set_trace()`。

### 2. Logging 最佳实践

**生产级日志配置：**

```python
import logging
import sys
import json
from datetime import datetime

# 结构化 JSON 日志（便于 ELK/Loki 采集）
class JsonFormatter(logging.Formatter):
    def format(self, record):
        log_entry = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "line": record.lineno,
        }
        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)
        if extra := getattr(record, "extra_fields", None):
            log_entry.update(extra)
        return json.dumps(log_entry, ensure_ascii=False)

logger = logging.getLogger("app")
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(JsonFormatter())
logger.addHandler(handler)
logger.setLevel(logging.INFO)

# 使用
logger.info("用户登录成功", extra={"extra_fields": {"user_id": 42, "ip": "1.2.3.4"}})
```

**日志级别使用规范：**

| 级别 | 何时使用 |
|------|----------|
| `DEBUG` | 开发调试细节，变量值，步骤跟踪 |
| `INFO` | 关键业务操作（登录、下单、支付、API 调用） |
| `WARNING` | 预期外的但不阻塞流程的情况（重试、降级、配额接近） |
| `ERROR` | 操作失败但系统仍运行（单条数据处理失败） |
| `CRITICAL` | 系统级故障（数据库断开、Redis 不可用） |

**反模式：**

```python
# 错误！f-string 在日志调用时立即求值，即使该级别不输出
logger.debug(f"用户 {get_user_name(uid)} 执行操作 {trace_op()}")

# 正确！使用 %s 延迟格式化
logger.debug("用户 %s 执行操作 %s", get_user_name(uid), trace_op())

# 错误！模块级 logger
logger = logging.getLogger(__name__)  # 却是写在函数外面的，没问题
# 但不要这样用 → logger = logging.getLogger("hardcoded_name")
```

### 3. Traceback 分析

**常见错误模式及快速诊断：**

```python
# AttributeError: 'NoneType' object has no attribute 'xxx'
# 原因：函数返回了 None 或变量为 None
# 快速定位：
#   grep -n "return$" <file>           # 找裸 return
#   grep -n "\.xxx" <file>             # 找属性访问点

# ImportError: cannot import name 'xxx' from 'yyy'
# 原因：循环导入，或 __init__.py 未导出
# 快速定位：
#   python -c "import yyy; print(dir(yyy))"  # 检查实际导出了什么

# KeyError: 'xxx'
# 原因：字典键不存在
# 修复：使用 dict.get('xxx', default) 或 collections.defaultdict

# RecursionError: maximum recursion depth exceeded
# 原因：递归没有终止条件或条件永远不满足
# 定位：
#   import sys; sys.setrecursionlimit(50)  # 调小限制让栈溢出更快出现
#   检查递归终止逻辑
```

**获取更多上下文：**

```python
import traceback
import sys

try:
    risky_operation()
except Exception:
    # 方法1：打印完整 traceback
    traceback.print_exc(file=sys.stderr)

    # 方法2：获取 traceback 对象
    exc_type, exc_value, exc_tb = sys.exc_info()
    # 打印每帧的局部变量
    for frame_summary in traceback.extract_tb(exc_tb):
        print(f"  File {frame_summary.filename}:{frame_summary.lineno} in {frame_summary.name}")
        print(f"    {frame_summary.line}")

    # 方法3：rich 库美化
    from rich.traceback import install
    install(show_locals=True)  # 所有未捕获异常自动美化
```

### 4. cProfile 性能剖析

```bash
# 基础：统计函数调用次数和耗时
python -m cProfile -s cumulative slow_script.py

# 输出格式：cumtime（累计耗时，含子调用）, tottime（自身耗时）
# 示例输出解读：
#   ncalls  tottime  percall  cumtime  percall filename:lineno(function)
#   100/1    0.003    0.000    8.500    8.500   app.py:45(handle_request)
#   ↑ 总调用100次，原始调用1次。该函数自身耗时 0.003s，累计耗时 8.5s → 瓶颈在它调用的子函数
```

**火焰图生成（推荐 snakeviz 可视化）：**

```bash
# 1. 生成统计文件
python -m cProfile -o output.prof slow_script.py

# 2. 可视化
pip install snakeviz
snakeviz output.prof
# 浏览器自动打开火焰图，点击放大瓶颈函数

# 3. 或者在代码中分模块剖析
import cProfile
import pstats
from io import StringIO

pr = cProfile.Profile()
pr.enable()
# ... 被测代码 ...
pr.disable()

s = StringIO()
ps = pstats.Stats(pr, stream=s).sort_stats('cumulative')
ps.print_stats(20)  # 打印 Top 20 慢函数
print(s.getvalue())
```

**定位内存泄漏：**

```bash
# tracemalloc：内置模块，追踪内存分配
python -c "
import tracemalloc
tracemalloc.start()
import your_app
your_app.run_snapshot()
snapshot = tracemalloc.take_snapshot()
for stat in snapshot.statistics('lineno')[:10]:
    print(stat)
"

# objgraph：可视化对象引用关系
pip install objgraph
# 在代码中: objgraph.show_most_common_types(limit=20)
```

## Examples

### 示例：诊断 API 响应缓慢

```python
# 问题：用户列表接口返回时间 > 3s

# 步骤 1：用 cProfile 定位
# python -m cProfile -s tottime -m pytest tests/test_user_api.py

# 步骤 2：发现 ORM 产生了 N+1 查询
# ┌─────────────────────────────────────────┐
# │ File: views.py:32 in user_list          │
# │ ncalls: 1, cumtime: 3.24s               │
# │ └─ File: views.py:35 in <genexpr>       │
# │    ncalls: 1000, cumtime: 3.20s ← 问题  │
# └─────────────────────────────────────────┘

# 步骤 3：在可疑代码处加断点验证
def user_list(request):
    users = User.objects.all()      # breakpoint()
    breakpoint()
    # (pdb) users.count()
    # → 1000
    # (pdb) users[0].profile.city   ← 触发额外查询！

# 步骤 4：修复
# users = User.objects.select_related('profile').all()
# 响应时间：3.24s → 0.15s
```

### 示例：调试多线程死锁

```python
import threading
import sys

# 在死锁发生时打印所有线程的栈
def dump_all_threads():
    for th in threading.enumerate():
        print(f"\n=== Thread {th.name} (alive={th.is_alive()}) ==="
        frame = sys._current_frames().get(th.ident)
        if frame:
            import traceback
            traceback.print_stack(frame)

# 或在 GDB 中：
# gdb -p <pid>
# (gdb) info threads
# (gdb) py-bt     # 需要 python-gdb.py
```
