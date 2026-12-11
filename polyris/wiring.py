"""What ``>>``, ``<<`` and a task's arguments connect: one rule for tasks, called tasks, steps, task groups and lists.

Each class once decided for itself what it could connect, and passed over the rest without a word.
``[a(), b()] >> c``, where ``c`` is a ``GlueTask`` or a task without its brackets, connected nothing, and ``c``
started together with ``a`` and ``b``. Here an operand of ``>>`` and ``<<`` is connected in full, or refused. An
argument may be any value, so ``held_in`` looks for tasks in the containers it knows, and other objects say nothing.
"""

from __future__ import annotations

from collections import deque
from collections.abc import ItemsView, KeysView, Mapping, ValuesView
from types import GeneratorType
from typing import TYPE_CHECKING, Any, List, Optional, Union

from .xcom import XComArg

if TYPE_CHECKING:  # circular-safe: annotation-only
    from .steps import Step
    from .task import Task

    Node = Union[Task, Step]

#: Where a task's argument is searched for tasks, next to mappings. Not every iterable: going over an open file or
#: an object of the user's own costs or changes something, and ``itertools.count()`` has no end.
_CONTAINERS = (list, tuple, set, frozenset, deque, KeysView, ValuesView, ItemsView, GeneratorType, map, filter, zip)


class Wired:
    """What can stand on either side of ``>>`` and ``<<``.

    A task and a step stand for themselves. A class that stands for others, as a task group does, says which
    of them wait for what comes before it (``_begins``), and which are waited for by what comes after (``_ends``).
    """

    def _begins(self) -> List[Any]:
        return [self]

    def _ends(self) -> List[Any]:
        return [self]

    def __rshift__(self, other: Any) -> Any:
        """``self >> other``: ``other`` waits for ``self``.

        Returns ``other``, so that a chain goes on from it.
        """
        return other if connect(self, other) else NotImplemented

    def __lshift__(self, other: Any) -> Any:
        """``self << other``: ``self`` waits for ``other``.

        Returns ``other`` too: for ``c << b << a`` Python evaluates ``(c << b) << a``, and returning ``self``
        made ``c`` wait for ``a``, and ``b`` for nothing.
        """
        return other if connect(other, self) else NotImplemented

    def __rrshift__(self, other: Any) -> Any:
        """``[a, b] >> self``: a list has no ``>>`` of its own."""
        return self if connect(other, self) else NotImplemented

    def __rlshift__(self, other: Any) -> Any:
        """``[a, b] << self``: nor a ``<<``."""
        return self if connect(self, other) else NotImplemented


def connect(upstream: Any, downstream: Any) -> bool:
    """Make everything ``downstream`` begins with wait for everything ``upstream`` ends with.

    False, with nothing connected, when either is of another kind: Python then asks the other operand, such as a
    ``Label``, and raises TypeError when it cannot either.
    """
    before, after = _nodes(upstream, ends=True), _nodes(downstream, ends=False)
    if before is None or after is None:
        return False
    for node in after:
        for dependency in before:
            node._add_dependency(dependency)
    return True


def held_in(argument: Any) -> List[Node]:
    """The tasks and steps that a task's argument holds, however deep in mappings, lists and generators: the task
    waits for each of them. The argument has no other use, so a generator may be used up here."""
    if isinstance(argument, XComArg):
        argument = argument.task_instance
    if isinstance(argument, Wired):
        return argument._ends()
    if isinstance(argument, Mapping):
        argument = [*argument.keys(), *argument.values()]
    if not isinstance(argument, _CONTAINERS):
        return []
    return [node for item in argument for node in held_in(item)]


def _nodes(operand: Any, *, ends: bool) -> Optional[List[Node]]:
    """The tasks and steps ``operand`` stands for on its side of the operator, or None for another kind of object."""
    if isinstance(operand, Wired):
        return operand._ends() if ends else operand._begins()
    if not isinstance(operand, list):
        return None
    found: List[Node] = []
    for item in operand:
        nodes = _nodes(item, ends=ends)
        if nodes is None:
            raise TypeError(f">> and << connect tasks, steps, task groups and lists of them; this list holds {item!r}.")
        found += nodes
    return found
