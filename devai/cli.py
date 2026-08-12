"""DevAI CLI --- 命令行入口。

交互式 AI 助手，支持：
  - devai             → 交互对话
  - devai "任务"       → 单次任务
  - devai skills      → 浏览技能
  - devai memory      → 记忆管理
  - devai config      → 配置管理
  - devai doctor      → 诊断
  - devai gateway start → 启动消息网关
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import click
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.status import Status
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from devai import __version__
from devai.agent import AIAgent, create_agent
from devai.skills.index import skills_list, skill_view
from devai.skills.manager import (
    create_skill,
    delete_skill,
    edit_skill,
    patch_skill,
)
from devai.utils import (
    cfg_get,
    ensure_dirs,
    get_config_dir,
    get_data_dir,
    get_devai_home,
    get_logs_dir,
    get_memories_dir,
    get_skills_dir,
    load_config,
    load_dotenv,
)

# ── Logging ──────────────────────────────────────────────────────────

logger = logging.getLogger("devai.cli")

# ── Rich console ─────────────────────────────────────────────────────

console = Console()
err_console = Console(stderr=True)

# ── Emoji indicators for tool calls ──────────────────────────────────

TOOL_EMOJI: dict[str, str] = {
    "Read": "\U0001F4D6",        # 📖
    "Write": "✏️",     # ✏️
    "Edit": "\U0001F58A️",  # 🖊️
    "Bash": "\U0001F4BB",        # 💻
    "Glob": "\U0001F50D",        # 🔍
    "Grep": "\U0001F50E",        # 🔎
    "WebSearch": "\U0001F310",   # 🌐
    "WebFetch": "⬇️",  # ⬇️
    "execute_command": "\U0001F4BB",
    "read_file": "\U0001F4D6",
    "write_file": "✏️",
    "edit_file": "\U0001F58A️",
    "search_files": "\U0001F50D",
    "search_content": "\U0001F50E",
    "web_search": "\U0001F310",
    "web_fetch": "⬇️",
    "memory": "\U0001F9E0",      # 🧠
    "skills_list": "\U0001F9E9", # 🧩
    "skill_view": "\U0001F50D",
    "delegate": "\U0001F91D",    # 🤝
    "default": "\U0001F527",     # 🔧
}


def _emoji_for_tool(name: str) -> str:
    return TOOL_EMOJI.get(name, TOOL_EMOJI["default"])


# ── Config helpers ───────────────────────────────────────────────────


def _resolve_model(config: dict[str, Any], model_override: Optional[str]) -> tuple[str, str]:
    """Parse model string into (provider, model).

    Priority: CLI arg > env > config file > default.
    """
    raw = model_override or os.environ.get("DEVAI_MODEL") or cfg_get(config, "agent.model", "deepseek:deepseek-chat")
    if ":" in raw:
        provider, model = raw.split(":", 1)
    else:
        provider, model = "deepseek", raw
    return provider.strip(), model.strip()


def _resolve_effort(config: dict[str, Any]) -> str:
    return os.environ.get("DEVAI_EFFORT") or cfg_get(config, "agent.effort", "xhigh")


def _resolve_max_iterations(config: dict[str, Any]) -> int:
    return int(os.environ.get("DEVAI_MAX_ITERATIONS", "0") or cfg_get(config, "agent.max_iterations", 100))


def _get_api_key(provider: str) -> Optional[str]:
    """Resolve API key from env vars."""
    env_map = {
        "deepseek": "DEEPSEEK_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "openai": "OPENAI_API_KEY",
        "moonshot": "MOONSHOT_API_KEY",
        "zhipu": "ZHIPU_API_KEY",
        "qwen": "QWEN_API_KEY",
        "baidu": "BAIDU_API_KEY",
    }
    key = os.environ.get(env_map.get(provider, ""), "")
    if key:
        return key
    # Try generic DEVAI_API_KEY
    return os.environ.get("DEVAI_API_KEY")


def _get_base_url(provider: str) -> Optional[str]:
    env_map = {
        "deepseek": "DEEPSEEK_BASE_URL",
        "anthropic": "ANTHROPIC_BASE_URL",
        "openai": "OPENAI_BASE_URL",
        "moonshot": "MOONSHOT_BASE_URL",
        "zhipu": "ZHIPU_BASE_URL",
        "qwen": "QWEN_BASE_URL",
    }
    return os.environ.get(env_map.get(provider, "")) or os.environ.get("DEVAI_BASE_URL")


# ── Setup/teardown helpers ───────────────────────────────────────────


def _setup_home() -> Path:
    """Ensure ~/.devai exists and load .env + logging."""
    home = get_devai_home()
    ensure_dirs(home)

    # Load .env
    dotenv_path = home / ".env"
    if dotenv_path.exists():
        for line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value

    # Configure logging
    log_dir = get_logs_dir(home)
    log_file = log_dir / f"devai-{datetime.now(timezone.utc).strftime('%Y%m%d')}.log"
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(str(log_file), encoding="utf-8"),
        ],
    )

    return home


def _print_banner() -> None:
    """Print the DevAI welcome banner."""
    banner = Panel(
        Text.from_markup(
            f"[bold cyan]DevAI[/bold cyan] [dim]v{__version__}[/dim]\n"
            "[dim]你的中文智能编程助手[/dim]\n\n"
            "[dim]"
            "命令: [bold]help[/bold] 帮助  "
            "[bold]:q / exit / quit[/bold] 退出  "
            "[bold]:reset[/bold] 重置会话  "
            "[bold]:stats[/bold] 统计"
            "[/dim]"
        ),
        border_style="cyan",
        padding=(1, 2),
    )
    console.print(banner)


# ── Chat command implementation ──────────────────────────────────────


def _display_tool_call(tool_name: str, args: dict[str, Any] | None, style: str = "dim") -> None:
    """Display a tool call invocation in a compact panel."""
    emoji = _emoji_for_tool(tool_name)

    if args:
        # Show key args
        brief_parts: list[str] = []
        for k, v in (args or {}).items():
            if k in ("command", "file_path", "query", "pattern", "prompt", "path"):
                s = str(v)
                if len(s) > 60:
                    s = s[:57] + "..."
                brief_parts.append(f"{k}={s!r}")
        brief = ", ".join(brief_parts[:3]) if brief_parts else ""
    else:
        brief = ""

    if brief:
        msg = f"  {emoji} [bold]{tool_name}[/bold] {brief}"
    else:
        msg = f"  {emoji} [bold]{tool_name}[/bold]"

    console.print(Text.from_markup(msg), style=style)


def _format_sdk_message(
    message: Any,
    *,
    show_tools: bool = True,
    show_errors: bool = True,
) -> Optional[str]:
    """Convert a claude-agent-sdk Message into displayable text.

    Returns None if nothing should be displayed for this message type.
    """
    if isinstance(message, str):
        return message

    msg_type = getattr(message, "type", None) or message.get("type", "unknown") if isinstance(message, dict) else "unknown"

    if isinstance(message, dict):
        content = message.get("content", "")
        if msg_type == "assistant":
            if isinstance(content, list):
                parts: list[str] = []
                for block in content:
                    if isinstance(block, dict):
                        bt = block.get("type", "")
                        if bt == "text":
                            parts.append(block.get("text", ""))
                        elif bt == "tool_use" and show_tools:
                            _display_tool_call(block.get("name", "unknown"), block.get("input", {}))
                        elif bt == "tool_result":
                            pass  # Don't show tool results by default
                return "".join(parts)
            elif isinstance(content, str):
                return content
        elif msg_type == "tool_result":
            return None
        elif msg_type == "error" and show_errors:
            err_text = message.get("error", str(message))
            return f"\n:warning: 错误：{err_text}"
        return None

    # Handle object with attributes
    msg_type = getattr(message, "type", None) or "unknown"
    if msg_type == "assistant":
        blocks = getattr(message, "content", [])
        if isinstance(blocks, str):
            return blocks
        parts: list[str] = []
        for block in blocks:
            bt = getattr(block, "type", None)
            if bt == "text":
                parts.append(getattr(block, "text", ""))
            elif bt == "tool_use" and show_tools:
                _display_tool_call(
                    getattr(block, "name", "unknown"),
                    getattr(block, "input", {}),
                )
        return "".join(parts)
    elif msg_type == "tool_result":
        return None
    elif msg_type == "error" and show_errors:
        return f"\n:warning: 错误：{getattr(message, 'error', str(message))}"

    return None


async def _run_chat_once(
    agent: AIAgent,
    prompt: str,
    no_stream: bool = False,
) -> None:
    """Run a single chat turn and display results."""
    accumulated = ""
    tool_count = 0
    live: Optional[Live] = None
    renderable: Any = ""

    try:
        async for message in agent.run(prompt):
            text = _format_sdk_message(message, show_tools=True)

            if text is None:
                continue

            if text.startswith("\n") and text.strip().startswith(("🔧", "📖", "✏️", "🖊", "💻", "🔍", "🔎", "🌐", "⬇", "🧠", "🧩", "🤝", "🔧", ":warn")):
                continue  # Already displayed via _display_tool_call

            # Check if message is a completed assistant turn
            msg_type = getattr(message, "type", None) or message.get("type", "") if isinstance(message, dict) else ""
            if msg_type == "assistant":
                accumulated = text  # Final content for this turn
            else:
                accumulated += text

        # Display final accumulated markdown
        if accumulated.strip():
            if tool_count > 0:
                console.print()
            md = Markdown(accumulated.strip(), code_theme="monokai")
            console.print(md)

    except asyncio.CancelledError:
        console.print("\n[yellow]已中断[/yellow]")
        raise
    except KeyboardInterrupt:
        console.print("\n[yellow]已中断[/yellow]")
    except Exception as exc:
        err_console.print(f"\n[red]错误：{exc}[/red]")


async def _chat_single(
    prompt: str,
    *,
    model_override: Optional[str] = None,
    no_stream: bool = False,
    home: Optional[Path] = None,
) -> None:
    """Execute a single non-interactive chat turn."""
    home = home or get_devai_home()
    config = load_config(home / "config.yaml")
    provider, model = _resolve_model(config, model_override)
    effort = _resolve_effort(config)
    max_iter = _resolve_max_iterations(config)
    api_key = _get_api_key(provider)
    base_url = _get_base_url(provider)

    agent = create_agent(
        model=model,
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        effort=effort,
        max_iterations=max_iter,
        home_dir=home,
    )

    await _run_chat_once(agent, prompt, no_stream=no_stream)


async def _chat_interactive(
    home: Path,
    *,
    model_override: Optional[str] = None,
    no_stream: bool = False,
) -> None:
    """Run an interactive chat session with prompt-toolkit input."""
    config = load_config(home / "config.yaml")
    provider, model = _resolve_model(config, model_override)
    effort = _resolve_effort(config)
    max_iter = _resolve_max_iterations(config)
    api_key = _get_api_key(provider)
    base_url = _get_base_url(provider)

    agent = create_agent(
        model=model,
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        effort=effort,
        max_iterations=max_iter,
        home_dir=home,
    )

    _print_banner()
    console.print(f"[dim]模型: {provider}:{model}  |  会话: {agent.session_id[:8]}...[/dim]")
    console.print()

    # Try to use prompt_toolkit for better input; fall back to input()
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.history import FileHistory
        from prompt_toolkit.styles import Style

        history_path = home / "data" / ".chat_history"
        history_path.parent.mkdir(parents=True, exist_ok=True)

        pt_style = Style.from_dict({
            "prompt": "bold cyan",
        })

        session = PromptSession(
            history=FileHistory(str(history_path)),
            style=pt_style,
        )
        use_pt = True
    except ImportError:
        use_pt = False
        session = None

    while True:
        try:
            if use_pt and session is not None:
                try:
                    user_input = await asyncio.get_event_loop().run_in_executor(
                        None,
                        lambda: session.prompt([("class:prompt", "devai> ")]),
                    )
                except (EOFError, KeyboardInterrupt):
                    console.print("\n[yellow]再见！[/yellow]")
                    break
            else:
                try:
                    user_input = input("devai> ")
                except (EOFError, KeyboardInterrupt):
                    console.print("\n[yellow]再见！[/yellow]")
                    break

            user_input = user_input.strip() if user_input else ""

            if not user_input:
                continue

            # Handle special commands
            if user_input in (":q", ":quit", "exit", "quit", ":exit"):
                console.print("[yellow]再见！[/yellow]")
                break
            elif user_input == ":reset":
                agent.reset()
                console.print(f"[green]会话已重置。新会话 ID: {agent.session_id[:8]}...[/green]")
                continue
            elif user_input == ":stats":
                stats = agent.get_usage_report()
                tbl = Table(title="会话统计")
                tbl.add_column("指标", style="cyan")
                tbl.add_column("值", style="green")
                tbl.add_row("会话 ID", stats["session_id"][:16] + "...")
                tbl.add_row("模型", stats["model"])
                tbl.add_row("轮数", str(stats["turns"]))
                tbl.add_row("输入 Tokens", f"{stats['input_tokens']:,}")
                tbl.add_row("输出 Tokens", f"{stats['output_tokens']:,}")
                tbl.add_row("运行时间", f"{stats['duration_seconds']:.0f}s")
                console.print(tbl)
                continue
            elif user_input == ":clear":
                console.clear()
                _print_banner()
                continue
            elif user_input.startswith(":model "):
                new_model = user_input[7:].strip()
                if new_model:
                    if ":" in new_model:
                        agent.provider, agent.model = new_model.split(":", 1)
                    else:
                        agent.model = new_model
                    console.print(f"[green]模型已切换至: {agent.provider}:{agent.model}[/green]")
                continue
            elif user_input.startswith(":goal "):
                # Goal 判官模式（参考 Hermes goals.py）：设定持久会话目标，
                # 后续每轮由 judge 判定是否自动续跑（web/API 会话生效）。
                goal_text = user_input[6:].strip()
                try:
                    from devai.goals.manager import clear_goal, set_goal
                    if goal_text:
                        set_goal(agent.session_id, goal_text)
                        console.print(f"[green]目标已设定: {goal_text[:60]}[/green]")
                    else:
                        clear_goal(agent.session_id)
                        console.print("[green]目标已清除[/green]")
                except Exception as exc:
                    console.print(f"[yellow]goal 设置失败: {exc}[/yellow]")
                continue
            elif user_input.startswith(":"):
                console.print(f"[yellow]未知命令: {user_input}[/yellow]")
                continue

            # Normal chat turn
            await _run_chat_once(agent, user_input, no_stream=no_stream)
            console.print()

        except KeyboardInterrupt:
            console.print("\n[yellow]按 Ctrl+C 再次退出，或输入 :q[/yellow]")
            continue
        except Exception as exc:
            err_console.print(f"[red]错误：{exc}[/red]")
            continue


# ── Click command group ──────────────────────────────────────────────


class _DevAIGroup(click.Group):
    """修复 click 8.4 的 argument+subcommand 冲突。

    click 8.4 中，group 同时有 ``argument`` 和 subcommand 时，argument 会
    优先吞掉第一个 token（如 ``devai gateway start`` 里 "gateway" 被当作
    prompt 参数，导致 "No such command 'start'"）。这里不声明 argument，
    而是把「首个位置参数若不是已注册命令，则当作单次模式 prompt」的逻辑
    放在 parse_args 里处理，保证 subcommand 与单次模式都正常工作。
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        # 用 Command.parse_args（跳过 Group 的 subcommand 分流），拿到完整 rest
        rest = click.Command.parse_args(self, ctx, args)
        if rest:
            first = rest[0]
            if first in self.commands:
                # 已知子命令 → 走正常 subcommand 解析
                ctx._protected_args, ctx.args = rest[:1], rest[1:]
            else:
                # 非已知命令 → 单次模式：全部作为 prompt 交给 main
                ctx._protected_args = []
                ctx.args = list(rest)
        return ctx.args


@click.group(
    invoke_without_command=True,
    cls=_DevAIGroup,
)
@click.version_option(version=__version__, prog_name="DevAI")
@click.option("--model", "-m", help="模型 (provider:model)")
@click.option("--no-stream", is_flag=True, help="禁用流式输出")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
@click.pass_context
def main(
    ctx: click.Context,
    model: Optional[str],
    no_stream: bool,
    home: Optional[str],
) -> None:
    """DevAI — 面向中文开发者的智能编程助手。

    直接运行进入交互对话，或传入任务文本执行单次任务。
    """
    if ctx.invoked_subcommand is not None:
        return

    # 单次模式：prompt 从剩余位置参数取（不再声明 click argument，避免
    # 与 subcommand 冲突。_DevAIGroup.parse_args 已把非命令 token 放入 ctx.args）
    prompt = next(iter(ctx.args), None)

    home_path = Path(home).expanduser().resolve() if home else _setup_home()

    if prompt:
        # Single-shot mode
        try:
            asyncio.run(_chat_single(prompt, model_override=model, no_stream=no_stream, home=home_path))
        except KeyboardInterrupt:
            console.print("\n[yellow]已中断[/yellow]")
            sys.exit(0)
        except Exception as exc:
            err_console.print(f"[red]错误：{exc}[/red]")
            sys.exit(1)
    else:
        # Interactive mode
        try:
            asyncio.run(_chat_interactive(home_path, model_override=model, no_stream=no_stream))
        except KeyboardInterrupt:
            console.print("\n[yellow]再见！[/yellow]")
            sys.exit(0)
        except Exception as exc:
            err_console.print(f"[red]错误：{exc}[/red]")
            sys.exit(1)


# ── skills command ───────────────────────────────────────────────────


@main.command("skills")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
@click.option("--name", "-n", help="查看指定技能的完整内容")
@click.option("--create", "create_name", help="创建新技能 (名称)")
@click.option("--category", "-c", default="general", help="技能分类")
@click.option("--content", help="技能内容 (SKILL.md)")
@click.option("--delete", "delete_name", help="归档技能 (名称)")
def skills_cmd(
    home: Optional[str],
    name: Optional[str],
    create_name: Optional[str],
    category: str,
    content: Optional[str],
    delete_name: Optional[str],
) -> None:
    """浏览和管理已安装的技能。

    不带参数列出所有技能，--name 查看技能详情。
    """
    home_path = Path(home).expanduser().resolve() if home else get_devai_home()
    skills_dir = get_skills_dir(home_path)

    # Delete / archive
    if delete_name:
        result = delete_skill(delete_name, skills_dir)
        if result["success"]:
            console.print(f"[green]技能 '{delete_name}' 已归档至 {result['archived_path']}[/green]")
        else:
            err_console.print(f"[red]{result['error']}[/red]")
        return

    # Create
    if create_name:
        if not content:
            err_console.print("[red]创建技能需要 --content。使用管道或文件重定向提供 SKILL.md 内容。[/red]")
            sys.exit(1)
        result = create_skill(create_name, category, content, skills_dir)
        if result["success"]:
            console.print(f"[green]技能 '{create_name}' 已创建：{result['path']}[/green]")
        else:
            err_console.print(f"[red]{result['error']}[/red]")
        return

    # View single skill
    if name:
        result = skill_view(name, skills_dir)
        if result["success"]:
            console.print(Rule(title=f"[bold cyan]{result['name']}[/bold cyan]"))
            if result.get("metadata"):
                meta = result["metadata"]
                for k, v in meta.items():
                    console.print(f"  [dim]{k}:[/dim] {v}")
                console.print()
            if result.get("content"):
                md = Markdown(result["content"], code_theme="monokai")
                console.print(md)
            if result.get("support_files"):
                console.print()
                console.print("[dim]关联文件:[/dim]")
                for f in result["support_files"]:
                    console.print(f"  [dim]- {f}[/dim]")
        else:
            err_console.print(f"[red]{result['error']}[/red]")
        return

    # List all skills
    skills = skills_list(skills_dir)
    if not skills:
        console.print("[yellow]没有已安装的技能。[/yellow]")
        console.print(f"[dim]将 SKILL.md 放入 {skills_dir}/<name>/ 即可安装。[/dim]")
        return

    tbl = Table(title="已安装技能", border_style="dim")
    tbl.add_column("名称", style="bold cyan")
    tbl.add_column("分类", style="dim")
    tbl.add_column("版本", style="dim")
    tbl.add_column("描述", style="green")

    for s in sorted(skills, key=lambda x: x.get("name", "")):
        tbl.add_row(
            s.get("name", "?"),
            s.get("category", "general"),
            s.get("version", ""),
            s.get("description", "")[:80],
        )

    console.print(tbl)
    console.print()
    console.print("[dim]使用 --name <技能名> 查看完整内容。[/dim]")


# ── memory command ───────────────────────────────────────────────────


@main.command("memory")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
@click.option("--list", "list_target", flag_value="all", default=True, help="列出所有记忆条目")
@click.option("--target", "-t", type=click.Choice(["memory", "user"]), default="memory", help="目标存储")
@click.option("--add", "-a", "add_content", help="添加新记忆条目")
@click.option("--remove", "-r", "remove_content", help="删除匹配的记忆条目")
@click.option("--search", "-s", "search_query", help="搜索记忆条目")
def memory_cmd(
    home: Optional[str],
    list_target: bool,
    target: str,
    add_content: Optional[str],
    remove_content: Optional[str],
    search_query: Optional[str],
) -> None:
    """管理持久记忆。

    记忆存储于 ~/.devai/memories/ 目录，使用 § 分隔符存储。
    """
    from devai.memory.store import MemoryStore, DEFAULT_MEMORY_CHAR_LIMIT, DEFAULT_USER_CHAR_LIMIT

    home_path = Path(home).expanduser().resolve() if home else get_devai_home()
    config = load_config(home_path / "config.yaml")
    mem_dir = get_memories_dir(home_path)

    store = MemoryStore(
        mem_dir,
        memory_char_limit=cfg_get(config, "memory.memory_char_limit", DEFAULT_MEMORY_CHAR_LIMIT),
        user_char_limit=cfg_get(config, "memory.user_char_limit", DEFAULT_USER_CHAR_LIMIT),
    )
    store.load_from_disk()

    # Add
    if add_content is not None:
        result = store.add(target, add_content)
        if result.startswith("Error"):
            err_console.print(f"[red]{result}[/red]")
        else:
            store.save_to_disk()
            console.print(f"[green]{result}[/green]")
        return

    # Remove
    if remove_content is not None:
        result = store.remove(target, remove_content)
        if result.startswith("Error"):
            err_console.print(f"[red]{result}[/red]")
        else:
            store.save_to_disk()
            console.print(f"[green]{result}[/green]")
        return

    # Search
    if search_query is not None:
        entries = store.memory_entries if target == "memory" else store.user_entries
        matches = [e for e in entries if search_query.lower() in e.lower()]
        if not matches:
            console.print(f"[yellow]未在 {target} 中找到匹配 '{search_query}' 的条目。[/yellow]")
        else:
            console.print(f"[bold]在 {target} 中找到 {len(matches)} 个匹配:[/bold]")
            for i, entry in enumerate(matches, 1):
                console.print(Panel(entry, title=f"#{i}", border_style="dim"))
        return

    # List
    entries = store.memory_entries if target == "memory" else store.user_entries
    if not entries:
        console.print(f"[yellow]{target} 中没有记忆条目。[/yellow]")
        return

    console.print(f"[bold]{target.upper()}.md ({len(entries)} 条目)[/bold]")
    console.print()
    for i, entry in enumerate(entries, 1):
        console.print(Panel(
            entry,
            title=f"条目 #{i} ({len(entry)} 字符)",
            border_style="dim",
        ))


# ── config command ───────────────────────────────────────────────────


@main.command("config")
@click.argument("key", required=False)
@click.argument("value", required=False)
@click.option("--home", "-H", help="DevAI 主目录", default=None)
@click.option("--delete", "-d", is_flag=True, help="删除指定配置项")
@click.option("--list", "-l", "list_all", is_flag=True, help="列出所有配置")
def config_cmd(
    key: Optional[str],
    value: Optional[str],
    home: Optional[str],
    delete: bool,
    list_all: bool,
) -> None:
    """管理 DevAI 配置。

    读取或写入 ~/.devai/config.yaml 中的配置项。

    示例:
        devai config agent.model deepseek:deepseek-chat
        devai config --list
        devai config agent.effort --delete
    """
    import yaml as _yaml

    home_path = Path(home).expanduser().resolve() if home else get_devai_home()
    config_path = home_path / "config.yaml"

    # Load existing config
    config: dict[str, Any] = {}
    if config_path.exists():
        try:
            config = _yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except _yaml.YAMLError as exc:
            err_console.print(f"[red]配置文件解析错误：{exc}[/red]")
            sys.exit(1)

    # List mode
    if list_all:
        if not config:
            console.print("[yellow]配置文件为空。[/yellow]")
        else:
            console.print(f"[bold]配置 ({config_path})[/bold]")
            console.print()

            def _dump_tree(data: dict[str, Any], tree: Optional[Tree] = None, prefix: str = "") -> Tree:
                if tree is None:
                    tree = Tree("")
                    tree.hide_root = True
                for k, v in data.items():
                    full_key = f"{prefix}.{k}" if prefix else k
                    if isinstance(v, dict):
                        branch = tree.add(f"[bold cyan]{k}[/bold cyan]")
                        _dump_tree(v, branch, full_key)
                    elif isinstance(v, list):
                        tree.add(f"[cyan]{k}[/cyan] = [green]{json.dumps(v, ensure_ascii=False)}[/green]")
                    else:
                        tree.add(f"[cyan]{k}[/cyan] = [green]{v!r}[/green]")
                return tree

            tree = _dump_tree(config)
            console.print(tree)
        return

    # No key → show all
    if key is None:
        if not config:
            console.print("[yellow]配置文件为空。[/yellow]")
            console.print(f"[dim]配置文件路径: {config_path}[/dim]")
        else:
            import yaml as _y2
            console.print(_y2.dump(config, allow_unicode=True, default_flow_style=False))
        return

    # Delete
    if delete:
        keys = key.split(".")
        d = config
        for k in keys[:-1]:
            if k not in d or not isinstance(d[k], dict):
                console.print(f"[yellow]配置项 '{key}' 不存在。[/yellow]")
                return
            d = d[k]
        last = keys[-1]
        if last in d:
            del d[last]
            config_path.write_text(_yaml.dump(config, allow_unicode=True, default_flow_style=False), encoding="utf-8")
            console.print(f"[green]已删除 '{key}'。[/green]")
        else:
            console.print(f"[yellow]配置项 '{key}' 不存在。[/yellow]")
        return

    # Set
    if value is not None:
        # Parse value as YAML (supports bool, int, list, dict, string)
        try:
            parsed = _yaml.safe_load(value)
        except _yaml.YAMLError:
            parsed = value

        keys = key.split(".")
        d = config
        for k in keys[:-1]:
            if k not in d:
                d[k] = {}
            if not isinstance(d[k], dict):
                d[k] = {}
            d = d[k]
        d[keys[-1]] = parsed

        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(_yaml.dump(config, allow_unicode=True, default_flow_style=False), encoding="utf-8")
        console.print(f"[green]已设置 '{key}' = {parsed!r}[/green]")
        return

    # Get
    val = cfg_get(config, key)
    if val is not None:
        if isinstance(val, (dict, list)):
            import yaml as _y3
            console.print(_y3.dump(val, allow_unicode=True, default_flow_style=False))
        else:
            console.print(str(val))
    else:
        console.print(f"[yellow]配置项 '{key}' 未设置。[/yellow]")


# ── doctor command ───────────────────────────────────────────────────


@main.command("doctor")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
def doctor_cmd(home: Optional[str]) -> None:
    """诊断 DevAI 环境配置。

    检查 Python 版本、依赖项、配置文件、API 密钥等。
    """
    home_path = Path(home).expanduser().resolve() if home else get_devai_home()

    console.print(Rule(title="[bold cyan]DevAI 环境诊断[/bold cyan]"))
    console.print()

    checks: list[tuple[str, bool, str]] = []

    # Python version
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks.append((
        "Python 版本",
        py_ok,
        f"{py_ver} {'✓' if py_ok else '✗ (需要 3.11+)'}",
    ))

    # Home directory
    home_ok = home_path.exists()
    checks.append((
        "DevAI 主目录",
        home_ok,
        str(home_path),
    ))

    # Config file
    config_path = home_path / "config.yaml"
    config_ok = config_path.exists()
    if config_ok:
        config = load_config(config_path)
        model = cfg_get(config, "agent.model", "未设置")
        checks.append(("配置文件", True, f"model={model}"))
    else:
        checks.append(("配置文件", False, f"{config_path} 不存在"))

    # .env file
    env_path = home_path / ".env"
    env_ok = env_path.exists()
    checks.append((".env 文件", env_ok, str(env_path)))

    # Directories
    for name, getter in [
        ("记忆目录", get_memories_dir),
        ("技能目录", get_skills_dir),
        ("日志目录", get_logs_dir),
        ("数据目录", get_data_dir),
    ]:
        d = getter(home_path)
        checks.append((name, d.is_dir(), str(d)))

    # Dependencies
    deps = [
        ("click", "click"),
        ("rich", "rich"),
        ("yaml", "yaml (PyYAML)"),
        ("litellm", "litellm"),
        ("anthropic", "anthropic"),
        ("prompt_toolkit", "prompt-toolkit"),
    ]
    for mod_name, disp_name in deps:
        try:
            __import__(mod_name)
            checks.append((disp_name, True, "已安装"))
        except ImportError:
            checks.append((disp_name, False, "未安装"))

    # API keys
    for provider, env_var in [
        ("DeepSeek", "DEEPSEEK_API_KEY"),
        ("Anthropic", "ANTHROPIC_API_KEY"),
        ("OpenAI", "OPENAI_API_KEY"),
        ("Moonshot", "MOONSHOT_API_KEY"),
    ]:
        has_key = bool(os.environ.get(env_var, ""))
        checks.append((
            f"{provider} API Key",
            has_key,
            "已设置" if has_key else "未设置",
        ))

    # System encoding
    import locale
    try:
        enc = locale.getpreferredencoding()
    except Exception:
        enc = "unknown"
    checks.append(("系统编码", enc.lower() in ("utf-8", "utf8"), enc))

    # Display results
    tbl = Table(border_style="dim")
    tbl.add_column("检查项", style="bold")
    tbl.add_column("状态", style="")
    tbl.add_column("详情", style="dim")

    all_ok = True
    for name, ok, detail in checks:
        status_icon = "[green]✓[/green]" if ok else "[red]✗[/red]"
        tbl.add_row(name, status_icon, detail)
        if not ok:
            all_ok = False

    console.print(tbl)
    console.print()

    if all_ok:
        console.print("[green]所有检查通过！DevAI 环境配置正常。[/green]")
    else:
        console.print("[yellow]部分检查未通过。请根据上述提示修复。[/yellow]")


# ── gateway command ──────────────────────────────────────────────────


@main.group("gateway")
def gateway() -> None:
    """消息网关管理。

    启动、停止、管理多平台消息网关。

    支持的平台: CLI, 企业微信, 飞书, 微信(iLink)
    """
    pass


@gateway.command("wechat-login")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
def gateway_wechat_login(home: Optional[str]) -> None:
    """微信(iLink)扫码登录：绑定个人微信机器人，获取连接凭据。

    终端会打印二维码（或 liteapp 链接），用手机微信「扫一扫」扫码，
    在手机微信里确认后完成绑定。凭据保存到 ~/.devai/weixin/ 并写入
    config.yaml 的 platforms.weixin 段，之后 `devai gateway start -p weixin`
    或随 web 服务启动即可连接。

    示例:
        devai gateway wechat-login
    """
    import asyncio

    from devai.platforms.weixin_ilink import qr_login

    try:
        creds = asyncio.run(qr_login())
    except KeyboardInterrupt:
        err_console.print("\n[yellow]已取消。[/yellow]")
        raise SystemExit(1) from None
    if not creds:
        err_console.print("[red]微信登录失败或超时，请重试。[/red]")
        raise SystemExit(1)

    # 写入 config.yaml platforms.weixin 段
    home_path = Path(home).expanduser().resolve() if home else _setup_home()
    config_path = home_path / "config.yaml"
    config = load_config(config_path) if config_path.is_file() else {}
    platforms = config.setdefault("platforms", {})
    if isinstance(platforms, list):
        # 新格式：显式列表 → 追加/更新 weixin 条目
        entry = next((e for e in platforms if isinstance(e, dict) and e.get("platform") == "weixin"), None)
        if entry is None:
            entry = {"platform": "weixin"}
            platforms.append(entry)
        entry["enabled"] = True
        entry.setdefault("settings", {})
        entry["settings"]["account_id"] = creds["account_id"]
        entry["settings"]["token"] = creds["token"]
        if creds.get("base_url"):
            entry["settings"]["base_url"] = creds["base_url"]
    else:
        platforms["enabled"] = [p for p in platforms.get("enabled", []) if p != "weixin"] + ["weixin"]
        weixin_cfg = platforms.setdefault("weixin", {})
        weixin_cfg["account_id"] = creds["account_id"]
        weixin_cfg["token"] = creds["token"]
        if creds.get("base_url"):
            weixin_cfg["base_url"] = creds["base_url"]

    from devai.utils import save_config

    save_config(config, config_path)
    console.print(
        f"[bold green]✅ 微信绑定成功！[/bold green] account_id={creds['account_id']}\n"
        f"已写入 {config_path}\n"
        f"启动方式：`devai gateway start -p weixin` 或直接重启 web 服务（随启）。"
    )


@gateway.command("start")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
@click.option("--platforms", "-p", multiple=True, help="启用的平台 (可多次指定)")
@click.option("--port", type=int, default=8080, help="HTTP 服务端口")
@click.option("--host", default="0.0.0.0", help="HTTP 绑定地址")
def gateway_start(
    home: Optional[str],
    platforms: tuple[str, ...],
    port: int,
    host: str,
) -> None:
    """启动消息网关服务。

    启动后可通过配置的 Webhook 地址接收来自各平台的消息，
    并转发到 DevAI Agent 处理。

    示例:
        devai gateway start --platforms cli wecom
        devai gateway start -p feishu --port 9090
    """
    home_path = Path(home).expanduser().resolve() if home else _setup_home()
    config = load_config(home_path / "config.yaml")

    # Determine platforms to enable
    enabled = list(platforms) if platforms else cfg_get(config, "platforms.enabled", ["cli"])
    if not enabled:
        enabled = ["cli"]

    console.print(Rule(title="[bold cyan]DevAI 消息网关[/bold cyan]"))
    console.print()

    # Display configuration
    tbl = Table(title="网关配置", border_style="dim")
    tbl.add_column("项目", style="bold cyan")
    tbl.add_column("值", style="green")
    tbl.add_row("绑定地址", f"{host}:{port}")
    tbl.add_row("DevAI 主目录", str(home_path))
    tbl.add_row("启用平台", ", ".join(enabled))
    console.print(tbl)
    console.print()

    # 使用 GatewayRunner 启动（包含完整消息处理管道：认证 → Agent → 回复）。
    # 飞书适配器走 WebSocket 长连接，无需 HTTP 回调端口；--port/--host
    # 保留仅供未来 webhook 模式（wechat/wecom）使用。
    from devai.gateway.config import GatewayConfig, PlatformConfig
    from devai.gateway.runner import GatewayRunner

    gw_config = GatewayConfig.load(config_path=str(home_path / "config.yaml"))
    # 命令行 --platforms 覆盖 config.yaml 的 enabled 状态
    enabled_set = {p.strip().lower() for p in enabled}
    for pc in gw_config.platforms:
        pc.enabled = pc.platform in enabled_set
    # 命令行指定但 config 里缺配置的平台：补一个空条目，让适配器带默认值实例化
    known = {pc.platform for pc in gw_config.platforms}
    for pname in enabled:
        if pname not in known:
            gw_config.platforms.append(PlatformConfig(platform=pname, enabled=True))

    console.print()
    console.print(f"[bold green]网关已启动于 {host}:{port}[/bold green]")
    console.print("[dim]按 Ctrl+C 停止...[/dim]")
    console.print()

    runner = GatewayRunner(gw_config)
    try:
        asyncio.run(runner.start())
    except RuntimeError as exc:
        err_console.print(f"[red]{exc}[/red]")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        console.print("\n[yellow]网关已停止。[/yellow]")


@gateway.command("status")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
def gateway_status(home: Optional[str]) -> None:
    """查看网关运行状态。"""
    home_path = Path(home).expanduser().resolve() if home else get_devai_home()
    config = load_config(home_path / "config.yaml")

    console.print("[bold]消息网关状态[/bold]")
    console.print()
    console.print("[yellow]网关未在运行中（当前进程无法检测其他进程的网关实例）。[/yellow]")
    console.print(f"[dim]配置文件: {home_path / 'config.yaml'}[/dim]")

    enabled = cfg_get(config, "platforms.enabled", [])
    if enabled:
        console.print(f"[dim]已配置平台: {', '.join(enabled)}[/dim]")
    else:
        console.print("[dim]未配置消息平台。[/dim]")


# ── 插件管理 ──────────────────────────────────────────────────────────


@main.group("plugin")
def plugin() -> None:
    """插件管理。

    插件 = 技能 + Python 工具 + 钩子的一体化扩展包，可自装/卸载。
    """
    pass


@plugin.command("list")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
def plugin_list(home: Optional[str]) -> None:
    """列出已安装的插件。"""
    from devai.plugins.manager import get_plugin_manager

    _setup_home() if home is None else None
    mgr = get_plugin_manager()
    plugins = mgr.list()

    console.print(Rule(title="[bold cyan]已安装插件[/bold cyan]"))
    if not plugins:
        console.print("[yellow]没有已安装的插件。[/yellow]")
        console.print("安装示例: devai plugin install <zip 路径 / URL / 目录>")
        return
    tbl = Table(border_style="dim")
    tbl.add_column("名称", style="cyan")
    tbl.add_column("版本")
    tbl.add_column("描述")
    tbl.add_column("能力", justify="center")
    for p in plugins:
        caps = "".join(
            [k for k, v in [("S", p.get("has_skill")), ("T", p.get("has_tools")), ("H", p.get("has_hooks"))] if v]
        )
        tbl.add_row(p.get("name", "?"), p.get("version", ""), (p.get("description") or "")[:40], caps or "-")
    console.print(tbl)


@plugin.command("install")
@click.argument("source")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
@click.option("--force", "-f", is_flag=True, help="覆盖已存在的插件（升级）")
@click.option("--install-deps", is_flag=True, help="同时 pip install -r requirements.txt")
def plugin_install(source: str, home: Optional[str], force: bool, install_deps: bool) -> None:
    """安装插件（自动识别来源：.zip 文件 / http(s) URL / Git 仓库 / 本地目录）。"""
    from devai.plugins.manager import get_plugin_manager

    home_path = Path(home).expanduser().resolve() if home else _setup_home()
    mgr = get_plugin_manager()

    with Status("正在安装插件…", spinner="dots") as _:
        try:
            if source.startswith(("http://", "https://", "git+https://")):
                result = mgr.install_from_url(source, force=force)
            else:
                p = Path(source).expanduser().resolve()
                if p.is_file() and p.suffix.lower() == ".zip":
                    result = mgr.install_from_zip_bytes(p.read_bytes(), force=force)
                elif p.is_dir():
                    result = mgr.install_from_path(p, force=force)
                else:
                    console.print(f"[red]无法识别来源: {source}[/red]")
                    console.print("支持: .zip 文件路径 / http(s) URL / Git 仓库 / 本地目录")
                    return
        except Exception as e:
            console.print(f"[red]安装失败: {e}[/red]")
            return

    console.print(Rule(title=f"[bold green]插件 {result['name']} 安装完成[/bold green]"))
    tbl = Table(border_style="dim")
    tbl.add_column("能力", style="cyan")
    tbl.add_column("详情")
    tbl.add_row("版本", result.get("version", ""))
    tbl.add_row("工具", ", ".join(result.get("tools", [])) or "无")
    tbl.add_row("技能", "[技能] 已安装" if result.get("skill") else "无")
    tbl.add_row("钩子", f"{len(result.get('hooks', []))} 个" if result.get("hooks") else "无")
    console.print(tbl)
    deps = result.get("deps", [])
    if deps:
        console.print(f"[yellow]该插件声明了依赖：{', '.join(deps)}[/yellow]")
        console.print(f"[yellow]请手动执行: pip install -r {home_path / 'plugins' / result['name'] / 'requirements.txt'}[/yellow]")
        if install_deps:
            import subprocess
            console.print("[cyan]正在安装依赖…[/cyan]")
            r = subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(home_path / "plugins" / result["name"] / "requirements.txt")])
            if r.returncode != 0:
                console.print("[red]依赖安装失败，请手动重试。[/red]")

    # 热加载工具
    try:
        from devai.api.execution import rebuild_tools
        rebuild_tools()
    except Exception:
        pass


@plugin.command("uninstall")
@click.argument("name")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
def plugin_uninstall(name: str, home: Optional[str]) -> None:
    """卸载插件（清理技能、工具、钩子）。"""
    from devai.plugins.manager import get_plugin_manager

    _setup_home() if home is None else None
    mgr = get_plugin_manager()
    try:
        result = mgr.uninstall(name)
    except Exception as e:
        console.print(f"[red]卸载失败: {e}[/red]")
        return
    console.print(f"[bold green]插件 {name} 已卸载[/bold green]")
    console.print(f"移除工具: {', '.join(result.get('removed_tools', [])) or '无'}")
    console.print(f"移除钩子: {result.get('removed_hooks', 0)} 个")
    try:
        from devai.api.execution import rebuild_tools
        rebuild_tools()
    except Exception:
        pass


@plugin.command("show")
@click.argument("name")
@click.option("--home", "-H", help="DevAI 主目录", default=None)
def plugin_show(name: str, home: Optional[str]) -> None:
    """查看插件详情。"""
    from devai.plugins.manager import get_plugin_manager

    mgr = get_plugin_manager()
    try:
        info = mgr.get_info(name)
    except Exception as e:
        console.print(f"[red]{e}[/red]")
        return
    m = info.get("manifest", {})
    console.print(Rule(title=f"[bold cyan]插件 {name}[/bold cyan]"))
    tbl = Table(border_style="dim")
    tbl.add_column("字段", style="cyan")
    tbl.add_column("值")
    tbl.add_row("版本", str(m.get("version", "")))
    tbl.add_row("描述", str(m.get("description", "")))
    tbl.add_row("作者", str(m.get("author", "")))
    tbl.add_row("License", str(m.get("license", "")))
    tbl.add_row("工具", ", ".join(info.get("tools", [])) or "无")
    tbl.add_row("技能", "[技能] 已安装" if info.get("skill") else "无")
    console.print(tbl)
    hooks = info.get("hooks", [])
    if hooks:
        console.print("[bold]钩子[/bold]")
        for h in hooks:
            console.print(f"  [钩子] {h.get('event')} → {h.get('action')}{'' if h.get('enabled', True) else '（已禁用）'}")


# ── Entry point ──────────────────────────────────────────────────────


if __name__ == "__main__":
    main()
