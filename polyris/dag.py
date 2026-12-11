"""
DAG class for SFN-DSL.
"""

from typing import List, Optional, Dict, Any, TYPE_CHECKING, Tuple, Union
from dataclasses import dataclass, field
from datetime import datetime

from .constants import SCHEDULE_PRESETS
from .context import get_current_dag, push_dag_context, pop_dag_context

if TYPE_CHECKING:
    from .task import Task, TaskInstance
    from .task_group import TaskGroup
    from .steps import Step


def resolve_schedule(schedule: str, *, dag_id: str) -> Optional[str]:
    """The EventBridge expression of a time-based schedule: a preset's, or the expression itself.

    EventBridge Scheduler takes ``cron(...)``, ``rate(...)`` or ``at(...)`` only. A bare cron such
    as ``"0 9 * * MON-FRI"`` passed validation and failed the deploy, so anything else is refused
    with the form to write. ``polyris-init --schedule`` checks its value with this too.
    """
    expression = schedule.strip()
    if expression in SCHEDULE_PRESETS:
        return SCHEDULE_PRESETS[expression]
    if expression.startswith(("cron(", "rate(", "at(")):
        return expression
    presets = ", ".join(p for p in SCHEDULE_PRESETS if p != "@once")
    raise ValueError(
        f"DAG '{dag_id}': schedule {schedule!r} is neither a preset ({presets}) nor an EventBridge "
        f"expression. Write a cron as cron(minutes hours day-of-month month day-of-week year), e.g. "
        f"schedule=\"cron(0 9 ? * MON-FRI *)\" for weekdays at 09:00 UTC, or use rate(...)."
    )


@dataclass(eq=False)
class DAG:
    """
    Directed Acyclic Graph.

    Example:
        with DAG(
            dag_id="my-etl",
            schedule="@daily",
            start_date=datetime(2025, 1, 1),
            default_args={"retries": 0},
            group="orders",
            tags=["production"],
        ) as dag:
            ...

    `group` is the group the console's pipelines sidebar lists the pipeline
    under (compared without case); without one it is listed under Ungrouped.
    """
    dag_id: str
    description: str = ""
    
    # Scheduling
    # Can be:
    #   - str: "@daily", "@hourly", "cron(0 9 ? * MON-FRI *)", "rate(6 hours)" (time-based)
    #   - Asset: schedule=my_asset (triggered when asset is updated)
    #   - List[Asset]: schedule=[asset_a, asset_b] (AND - all must be ready)
    #   - AssetAll: schedule=[asset_a & asset_b] (explicit AND)
    #   - AssetAny: schedule=[asset_a | asset_b] (OR - any triggers)
    schedule: Any = None
    schedule_interval: Optional[str] = None  # Legacy alias for schedule
    trigger_assets: Optional[List[Any]] = None  # Alternative to schedule for asset triggers
    trigger_mode: str = "all"  # "all" (AND) or "any" (OR) for trigger_assets
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    
    # Default args for tasks: a default time limit for every task is execution_timeout here
    default_args: Dict[str, Any] = field(default_factory=dict)
    
    # Metadata
    tags: List[str] = field(default_factory=list)
    group: str = ""  # Pipeline group for sidebar grouping (e.g. "acme", "shopmart")
    owner: str = "polyris"
    
    # Behavior
    is_paused_upon_creation: Optional[bool] = None
    
    # Pipeline variables - computed at start, available to all tasks
    variables: Dict[str, str] = field(default_factory=dict)
    
    # Internal
    tasks: List['Task'] = field(default_factory=list, repr=False)
    steps: List['Step'] = field(default_factory=list, repr=False)  # Non-task steps
    _task_instances: List['TaskInstance'] = field(default_factory=list, repr=False)
    _current_task_group: Optional['TaskGroup'] = field(default=None, repr=False)
    _eventbridge_schedule: Optional[str] = field(default=None, repr=False)
    _asset_schedule: Any = field(default=None, repr=False)  # Normalized asset schedule
    
    def __post_init__(self):
        # Handle schedule_interval alias
        if self.schedule_interval and not self.schedule:
            self.schedule = self.schedule_interval
        
        # Check if schedule is asset-based
        from .assets import normalize_asset_schedule

        # Handle trigger_assets as alternative to schedule for asset triggers
        if self.trigger_assets is not None and self.schedule is None:
            if self.trigger_mode not in {"all", "any"}:
                raise ValueError(
                    f"trigger_mode must be 'all' or 'any', got {self.trigger_mode!r}"
                )
            # Convert trigger_assets to schedule based on trigger_mode
            if self.trigger_mode == "any":
                from .assets import AssetAny as _AssetAny
                self.schedule = _AssetAny(self.trigger_assets)
            else:  # "all" is default
                from .assets import AssetAll as _AssetAll
                self.schedule = _AssetAll(self.trigger_assets)

        # normalize_asset_schedule is the single source of truth for "does
        # this schedule value mean asset-triggered" (Asset, AssetRef,
        # AssetConsecutiveRef, AssetAll, AssetAny, AssetAlias, and lists
        # mixing any of them, in any position). A prior version of this
        # check duplicated a narrower type-test here (Asset/AssetAll/AssetAny
        # only, and only at schedule[0] for lists) — it silently missed
        # AssetRef/AssetConsecutiveRef entirely, so `schedule=asset.within(
        # hours=1)` or `schedule=[asset.within(hours=1), other_asset]`
        # deployed with is_asset_triggered=False and _eventbridge_schedule=
        # None: no trigger mechanism at all, not time-based, not
        # asset-triggered — the pipeline simply never ran automatically,
        # with no error anywhere to reveal why.
        normalized = normalize_asset_schedule(self.schedule) if not isinstance(self.schedule, str) else None
        is_asset_based = normalized is not None

        if is_asset_based:
            # Asset-triggered DAG - no cron schedule
            self._asset_schedule = normalized
            self._eventbridge_schedule = None
        elif isinstance(self.schedule, str):
            # Time-based schedule
            self.schedule = self.schedule.strip()  # " cron(...)" passed the check and failed the deploy
            self._eventbridge_schedule = resolve_schedule(self.schedule, dag_id=self.dag_id)
        elif self.schedule is not None:
            raise TypeError(
                f"Unrecognised schedule type: {type(self.schedule)!r}. "
                f"Expected a str (e.g. '@daily', 'rate(1 hour)'), "
                f"an Asset, a non-empty list of Assets, AssetAll, or AssetAny."
            )
    
    @property
    def is_asset_triggered(self) -> bool:
        """Check if this DAG is triggered by assets (not time-based)."""
        return self._asset_schedule is not None

    @property
    def schedule_expression(self) -> Optional[str]:
        """The EventBridge expression the pipeline's schedule fires on; None for a pipeline without one.

        ``schedule=None``, ``"@once"`` and a schedule on assets have none: polyris-deploy creates no
        schedule for the pipeline and needs no schedule role. Decide "has a schedule" from this, never
        from ``schedule``, which keeps ``"@once"`` as written.
        """
        return self._eventbridge_schedule

    @property
    def asset_schedule_info(self) -> Optional[Dict[str, Any]]:
        """Get asset schedule information for EventBridge rule generation."""
        if self._asset_schedule is None:
            return None
        return self._asset_schedule.to_dict()
    
    @classmethod
    def get_current_context(cls) -> Optional['DAG']:
        """Get current DAG from context stack."""
        return get_current_dag()
    
    def __enter__(self) -> 'DAG':
        """Enter DAG context."""
        push_dag_context(self)
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit DAG context."""
        pop_dag_context()
    
    def add_task(self, task: 'Task'):
        """Add a task to the DAG."""
        if task in self.tasks:
            return
        existing = self.task_dict.get(task.task_id)
        if existing is not None:
            raise ValueError(
                f"Duplicate task_id '{task.task_id}' in DAG '{self.dag_id}': "
                f"already registered by {existing!r}"
            )
        self.tasks.append(task)
        task._dag = self

        # Add to current task group if in one
        if self._current_task_group:
            self._current_task_group.add_task(task)
            task._used = True  # it belongs to this group, wherever it is called
    
    def add_step(self, step: 'Step'):
        """Add a non-task step (Wait, Pass, Succeed, a service call) to the DAG."""
        if step not in self.steps:
            self.steps.append(step)
            step._dag = self
            if self._current_task_group:
                self._current_task_group.add_step(step)
    
    def _add_task_instance(self, instance: 'TaskInstance'):
        """Track task instance."""
        if instance not in self._task_instances:
            self._task_instances.append(instance)
    
    @property
    def task_dict(self) -> Dict[str, 'Task']:
        """Get tasks as dict."""
        return {t.task_id: t for t in self.tasks}
    
    def get_task(self, task_id: str) -> Optional['Task']:
        """Get task by ID."""
        return self.task_dict.get(task_id)
    
    def topological_sort(self) -> List['Task']:
        """
        Return the tasks, each after everything it depends on, through a step too:
        ``a >> step >> b`` puts ``b`` after ``a``. Raises ValueError as ``sorted_nodes`` does.
        """
        from .task import Task

        return [node for node in self.sorted_nodes() if isinstance(node, Task)]

    def sorted_nodes(self) -> List[Union['Task', 'Step']]:
        """
        Return the tasks and the steps, each after everything it depends on.
        Raises ValueError naming the circle if tasks and steps depend on each other in one.

        Steps take part: a Glue, Lambda, Athena or ECS step runs as a row of the run, as a task
        does, so a circle can pass through one.
        """
        nodes: List[Union['Task', 'Step']] = [*self.tasks, *self.steps]
        # States: 0 = unvisited, 1 = in progress, 2 = done. By object, not by id: a task and a
        # step that share an id are refused elsewhere, with a message of their own.
        state = {id(node): 0 for node in nodes}
        result: List[Union['Task', 'Step']] = []
        # path is always empty at the start of each root's traversal: every
        # append on first visit is matched by a pop in the finalizing branch.
        path: List[Union['Task', 'Step']] = []

        for start in nodes:
            if state[id(start)] != 0:
                continue
            stack: List[Tuple[Union['Task', 'Step'], bool]] = [(start, False)]
            while stack:
                node, finalizing = stack[-1]
                key = id(node)
                if finalizing:
                    stack.pop()
                    path.pop()
                    state[key] = 2
                    result.append(node)
                    continue
                if key not in state:
                    raise ValueError(
                        f"'{node.node_id}' is referenced as a dependency but was "
                        f"not added to this DAG"
                    )
                if state[key] == 2:
                    stack.pop()
                    continue
                if state[key] == 1:
                    # The walk goes from a node to what it depends on: turned round, it reads as `>>` does
                    circle = [node, *reversed(path[[id(n) for n in path].index(key):])]
                    raise ValueError(f"Cycle detected in DAG: {' -> '.join(n.node_id for n in circle)}")
                state[key] = 1
                path.append(node)
                stack[-1] = (node, True)
                # reversed so first dep is pushed last → processed first (LIFO)
                for dep in reversed(node.dependencies):
                    stack.append((dep, False))

        return result

    def roots(self) -> List['Task']:
        """Get tasks with no Task dependencies (Steps don't count)."""
        from .task import Task
        return [t for t in self.tasks if not any(isinstance(d, Task) for d in t.dependencies)]
    
    def leaves(self) -> List['Task']:
        """Get tasks with no downstream tasks."""
        from .task import Task
        all_dep_ids = set()
        for t in self.tasks:
            for dep in t.dependencies:
                if isinstance(dep, Task):
                    all_dep_ids.add(dep.task_id)
        return [t for t in self.tasks if t.task_id not in all_dep_ids]
    
    def cli(self):
        """Generate CLI commands."""
        pass
    
    def test(self, execution_date: Optional[datetime] = None):
        """Test DAG."""
        print(f"Testing DAG: {self.dag_id}")
        for task in self.topological_sort():
            print(f"  Task: {task.task_id}")
            if task.python_callable:
                try:
                    result = task.python_callable()
                    print(f"    Result: {result}")
                except Exception as e:
                    print(f"    Error: {e}")


# Alias for backwards compatibility
Pipeline = DAG
