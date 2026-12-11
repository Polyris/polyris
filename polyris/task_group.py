"""
TaskGroup for SFN-DSL.

TaskGroup allows grouping tasks together.
"""

from typing import Any, Callable, Dict, List, Optional, Set, TYPE_CHECKING, Union
from dataclasses import dataclass, field
import functools

from .context import get_current_dag
from .steps import WRAPPER_STEP_TYPES
from .wiring import Wired

if TYPE_CHECKING:
    from .steps import Step
    from .task import Task, TaskInstance
    from .dag import DAG


@dataclass(eq=False)
class TaskGroup(Wired):
    """
    Group tasks together, to connect them as one. The group holds the tasks defined in it, those defined
    outside any group and first used in it, the Glue, Lambda, Athena and ECS steps made in it, and the
    groups inside it. Connect it once it is complete: what joins it later is not connected.

    Example:
        with TaskGroup("extract") as extract_group:
            @task
            def extract_orders(): pass
            
            @task  
            def extract_customers(): pass
        
        @task
        def transform(): pass
        
        extract_group >> transform()
    """
    group_id: str
    prefix_group_id: bool = True
    parent_group: Optional['TaskGroup'] = None
    tooltip: str = ""
    ui_color: str = "#ccc"
    ui_fgcolor: str = "#000"
    
    _tasks: List['Task'] = field(default_factory=list, repr=False)
    # What the operators connect, by id(), in the order it came: tasks, steps and groups.
    _held: Dict[int, Any] = field(default_factory=dict, repr=False)
    _task_instances: List['TaskInstance'] = field(default_factory=list, repr=False)
    _dag: Optional['DAG'] = field(default=None, repr=False)
    
    def __enter__(self) -> 'TaskGroup':
        """Enter TaskGroup context."""
        self._dag = get_current_dag()
        if self._dag:
            self.parent_group = self._dag._current_task_group
            if self.parent_group is not None:
                self.parent_group.hold(self)
            self._dag._current_task_group = self
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit TaskGroup context."""
        if self._dag:
            self._dag._current_task_group = self.parent_group
    
    def add_task(self, task: 'Task'):
        """Add task to group."""
        if task in self._tasks:  # pragma: no cover — dag.add_task returns early before this
            return
        new_id = f"{self.group_id}.{task.task_id}" if self.prefix_group_id else task.task_id
        if self._dag is not None:
            existing = self._dag.task_dict.get(new_id)
            if existing is not None and existing is not task:
                raise ValueError(
                    f"Duplicate task_id '{new_id}' in DAG '{self._dag.dag_id}': "
                    f"already registered by {existing!r}"
                )
        self._tasks.append(task)
        self.hold(task)
        if self.prefix_group_id:
            task.task_id = new_id
    
    def add_step(self, step: 'Step'):
        """Add a step to the group, under its own id. A direct step has no place in the order of the run."""
        if step.step_type in WRAPPER_STEP_TYPES:
            self.hold(step)

    def hold(self, member: Union['Task', 'Step', 'TaskGroup']) -> None:
        """Let the operators connect ``member`` with the group. A task defined outside keeps its id: only
        those defined in the group take its prefix."""
        self._held.setdefault(id(member), member)

    def _rows(self) -> List[Union['Task', 'Step']]:
        """The tasks and steps the group holds, with those of the groups inside it, each once."""
        rows: Dict[int, Any] = {}
        groups: Set[int] = set()
        left: List[Any] = [self]
        while left:
            member = left.pop()
            if not isinstance(member, TaskGroup):
                rows.setdefault(id(member), member)
            elif id(member) not in groups:  # two groups may be entered inside each other
                groups.add(id(member))
                left.extend(reversed(member._held.values()))
        return list(rows.values())

    @property
    def roots(self) -> List[Union['Task', 'Step']]:
        """The tasks and steps that wait for nothing in the group."""
        rows = self._rows()
        inside = {id(row) for row in rows}
        return [row for row in rows if all(id(dep) not in inside for dep in row.dependencies)]

    @property
    def leaves(self) -> List[Union['Task', 'Step']]:
        """The tasks and steps that nothing in the group waits for."""
        rows = self._rows()
        waited_for = {id(dep) for row in rows for dep in row.dependencies}
        return [row for row in rows if id(row) not in waited_for]

    def _begins(self) -> List[Union['Task', 'Step']]:
        self._refuse_empty()
        return self.roots

    def _ends(self) -> List[Union['Task', 'Step']]:
        self._refuse_empty()
        return self.leaves

    def _refuse_empty(self) -> None:
        """In ``a >> group >> b``, a group that holds nothing would leave ``b`` waiting for nothing."""
        if not self._rows():
            raise ValueError(f"Task group '{self.group_id}' holds no task, so there is nothing to connect. A task belongs "
                             f"to the group it is defined in, or else first used in, and a direct step such as SNSTask to "
                             f"none. Connect the group after its `with` block, and leave it out when it stays empty.")


def task_group(
    group_id: Optional[str] = None,
    prefix_group_id: bool = True,
    tooltip: str = "",
    ui_color: str = "#ccc",
    ui_fgcolor: str = "#000",
    **kwargs
):
    """
    Decorator to create a TaskGroup.
    
    Example:
        @task_group()
        def my_group():
            @task
            def task1(): pass
            @task
            def task2(): pass
        
        my_group()
    
    Or with parameters:
        @task_group(group_id="extraction", tooltip="Extract data")
        def extract_tasks():
            ...
    """
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **call_kwargs) -> TaskGroup:
            # Use function name as group_id if not provided
            nonlocal group_id
            if group_id is None:
                group_id_value = func.__name__
            else:
                group_id_value = group_id
            
            # Create TaskGroup
            group = TaskGroup(
                group_id=group_id_value,
                prefix_group_id=prefix_group_id,
                tooltip=tooltip or func.__doc__ or "",
                ui_color=ui_color,
                ui_fgcolor=ui_fgcolor,
            )
            
            # Enter group context and execute function
            with group:
                func(*args, **call_kwargs)
            
            return group
        
        return wrapper
    
    return decorator
