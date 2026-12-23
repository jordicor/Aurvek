# tools/__init__.py

from typing import List, Dict, Any, Callable

tools: List[Dict[str, Any]] = []
dramatiq_tasks = {}
function_handlers: Dict[str, Callable] = {}

def register_tool(tool: Dict[str, Any]):
    new_name = tool.get('function', {}).get('name', '')
    if new_name:
        for existing in tools:
            if existing.get('function', {}).get('name', '') == new_name:
                raise ValueError(
                    f"Duplicate tool name '{new_name}' in register_tool(). "
                    f"Each tool must have a unique name."
                )
    tools.append(tool)

def register_dramatiq_task(name: str, task):
    dramatiq_tasks[name] = task
    globals()[name] = task

def register_function_handler(function_name: str, handler: Callable):
    function_handlers[function_name] = handler

# Register the same product tools and actors in the app and worker. Maintenance
# and diagnostic CLI modules must not execute merely because tools is imported.
from tools import (  # noqa: E402,F401
    generate_images,
    generate_videos,
    perplexity,
    platform_help,
    qr_code,
    watchdog,
)

# Expose all Dramatiq tasks
globals().update(dramatiq_tasks)
