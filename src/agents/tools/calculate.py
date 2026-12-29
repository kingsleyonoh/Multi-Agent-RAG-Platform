"""Safe math evaluator tool for agents.

Evaluates mathematical expressions using bounded AST parsing and pre-operation
bit-length caps for safety and CPU/memory DoS protection.

Usage::

    from src.agents.tools.calculate import calculate
    result = await calculate(expression="2 + 3 * 4")
"""

from __future__ import annotations

import ast
import math
import operator
from typing import Union

import structlog

logger = structlog.get_logger(__name__)

_MAX_EXPRESSION_LENGTH = 256
_MAX_AST_NODES = 64
_MAX_EXPONENT = 100
_MAX_POW_BASE = 1_000_000
_MAX_RESULT_BITS = 1024

# Allowed binary operators
_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

# Allowed unary operators
_UNARY_OPERATORS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

# Blocked patterns — reject before parsing
_BLOCKED_KEYWORDS = {
    "__import__", "exec", "eval", "open", "compile",
    "getattr", "setattr", "delattr", "globals", "locals",
    "breakpoint", "input", "print",
}


def _value_bit_length(value: Union[int, float]) -> int:
    """Return the bit length of *value*'s integer magnitude, rejecting non-finite floats."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Arithmetic error: non-finite floating-point value")
        magnitude = abs(value)
        if magnitude < 1.0:
            return 0
        return int(math.floor(math.log2(magnitude))) + 1
    return abs(value).bit_length()


def _check_pow_bounds(left: Union[int, float], right: Union[int, float]) -> None:
    """Enforce strict exponent and estimated result bit-length caps before ``left ** right``."""
    if isinstance(left, float) and not math.isfinite(left):
        raise ValueError("Arithmetic error: non-finite base")
    if isinstance(right, float) and not math.isfinite(right):
        raise ValueError("Arithmetic error: non-finite exponent")

    if abs(right) > _MAX_EXPONENT:
        raise ValueError("Unsafe expression: exponent exceeds safe bounds")

    if left < 0 and isinstance(right, float) and not right.is_integer():
        raise ValueError("Arithmetic error: complex result not supported")

    if abs(left) > _MAX_POW_BASE and abs(right) > 10:
        raise ValueError("Unsafe expression: exponent exceeds safe bounds")

    left_bits = _value_bit_length(left)
    if left_bits > 0 and left_bits * abs(right) > _MAX_RESULT_BITS:
        raise ValueError("Unsafe expression: exponent result exceeds safe bit-length bounds")

    # Guard against float overflow when raising a small fraction (< 1) to a negative power
    if isinstance(left, float) and 0 < abs(left) < 1.0 and right < 0:
        estimated_bits = math.log2(1.0 / abs(left)) * abs(right)
        if estimated_bits > _MAX_RESULT_BITS:
            raise ValueError("Unsafe expression: exponent result exceeds safe bit-length bounds")


def _check_mult_bounds(left: Union[int, float], right: Union[int, float]) -> None:
    """Enforce strict estimated result bit-length cap before ``left * right``."""
    left_bits = _value_bit_length(left)
    right_bits = _value_bit_length(right)
    if left_bits + right_bits > _MAX_RESULT_BITS:
        raise ValueError("Unsafe expression: multiplication exceeds safe bit-length bounds")


def _safe_eval(node: ast.AST) -> Union[int, float]:
    """Recursively evaluate an AST node safely.

    Only allows numeric literals and bounded arithmetic operators.

    Raises:
        ValueError: On any unsupported node type or unsafe operation.
    """
    if isinstance(node, ast.Expression):
        return _safe_eval(node.body)

    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        if _value_bit_length(node.value) > _MAX_RESULT_BITS:
            raise ValueError("Unsafe expression: numeric literal exceeds safe bounds")
        return node.value

    if isinstance(node, ast.BinOp):
        op_func = _OPERATORS.get(type(node.op))
        if op_func is None:
            raise ValueError(f"Unsafe operator: {type(node.op).__name__}")
        left = _safe_eval(node.left)
        right = _safe_eval(node.right)

        if isinstance(node.op, ast.Pow):
            _check_pow_bounds(left, right)
        elif isinstance(node.op, ast.Mult):
            _check_mult_bounds(left, right)

        try:
            result = op_func(left, right)
        except (ZeroDivisionError, OverflowError) as exc:
            raise ValueError(f"Arithmetic error: {exc}") from exc

        if not isinstance(result, (int, float)) or isinstance(result, bool):
            raise ValueError("Arithmetic error: unsupported result type")
        if _value_bit_length(result) > _MAX_RESULT_BITS:
            raise ValueError("Unsafe expression: result exceeds safe bit-length bounds")
        return result

    if isinstance(node, ast.UnaryOp):
        op_func = _UNARY_OPERATORS.get(type(node.op))
        if op_func is None:
            raise ValueError(f"Unsafe unary operator: {type(node.op).__name__}")
        return op_func(_safe_eval(node.operand))

    raise ValueError(f"Unsafe expression node: {type(node).__name__}")


async def calculate(*, expression: str) -> Union[int, float]:
    """Safely evaluate a bounded mathematical expression.

    Args:
        expression: Math expression string (e.g. ``"2 + 3 * 4"``).

    Returns:
        Numeric result.

    Raises:
        ValueError: If expression contains unsafe operations, exceeds
            complexity bounds, or is invalid.
    """
    if not expression or len(expression) > _MAX_EXPRESSION_LENGTH:
        raise ValueError(
            f"Invalid expression length (must be 1..{_MAX_EXPRESSION_LENGTH} chars)"
        )

    # Pre-check for blocked keywords
    expr_lower = expression.lower()
    for keyword in _BLOCKED_KEYWORDS:
        if keyword in expr_lower:
            raise ValueError(f"Unsafe expression: contains blocked keyword '{keyword}'")

    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid expression: {exc}") from exc

    if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
        raise ValueError(f"Unsafe expression: exceeds maximum complexity ({_MAX_AST_NODES} nodes)")

    logger.debug("calculate_called", expression=expression[:100])
    return _safe_eval(tree)


# Tool metadata for registry
TOOL_NAME = "calculate"
TOOL_DESCRIPTION = "Evaluate a mathematical expression safely."
TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "expression": {
            "type": "string",
            "description": "Mathematical expression to evaluate",
        },
    },
    "required": ["expression"],
}
