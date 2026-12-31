"""The local notification preview must track the actual current worker contract.

Static inspection only; no Telegram bot or scheduler startup. A worker change
requires reviewing the preview rather than silently documenting old behavior.
"""
import ast
from pathlib import Path


def test_deadline_preview_matches_existing_scheduler_gate_and_normal_request():
    source = ast.parse((Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8"))
    worker = next(node for node in ast.walk(source)
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "deal_deadlines_once")
    expected = ast.parse(
        'settings.get("notify_deadlines", True) is False or settings.get("notify_sales", True) is False',
        mode="eval",
    ).body
    gates = [node for node in ast.walk(worker) if isinstance(node, ast.If)]
    assert any(ast.dump(node.test) == ast.dump(expected)
               and any(isinstance(statement, ast.Continue) for statement in node.body) for node in gates)
    sends = [node for node in ast.walk(worker)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "notify"]
    assert len(sends) == 1 and len(sends[0].args) == 2 and not sends[0].keywords

    notify = next(node for node in ast.walk(source)
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "notify")
    assert notify.args.args[-1].arg == "silent"
    assert ast.literal_eval(notify.args.defaults[-1]) is False
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
               and node.func.attr == "send_message"
               and any(keyword.arg == "disable_notification" and isinstance(keyword.value, ast.Name)
                       and keyword.value.id == "silent" for keyword in node.keywords)
               for node in ast.walk(notify))
