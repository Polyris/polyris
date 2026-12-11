"""
Centralized configuration for polyris.

Configuration is loaded from (in priority order):
1. CLI arguments  (--stage, --stack, --profile, --namespace)
2. Environment variables  (POLYRIS_NAMESPACE, POLYRIS_STAGE, POLYRIS_STACK, POLYRIS_REGION)
3. config.py in project root  (ENVIRONMENTS dict)

Example config.py in your pipelines repo:

    # The dict KEYS ("dev", "prod") are the stage names — that's what
    # --stage picks. Everything inside a stage's dict is the environment
    # config for that stage.
    ENVIRONMENTS = {
        "dev": {
            "stack_name": "polyris-dev",   # the platform stack polyris-up created: <namespace>-<stage>
            "namespace": "acme",
            "region": "us-east-1",
            "profile": "my-dev-profile",   # optional
            "account_id": "123456789012",  # optional guard
            "roles": {
                # a role of the platform's account: only under the path /polyris-tasks/
                "etl": "arn:aws:iam::123456789012:role/polyris-tasks/etl-role",
                # a role in another account
                "warehouse": "arn:aws:iam::333333333333:role/warehouse-role",
            },
        },
        "prod": {
            "stack_name": "polyris-prod",
            "namespace": "acme",
            "region": "us-east-1",
        },
    }

    DEFAULT_STAGE = "dev"

Usage:
    from polyris.config import config

    print(config.namespace)
    print(config.stage)
    print(config.stack_name)
    print(config.profile)
    role = config.roles["etl"]

See docs/reference/CONFIGURATION.md for details.
"""

import ast
import importlib.util
import os
from pathlib import Path
from typing import Any, Dict, Optional


def _has_environments_assignment(config_path: Path) -> bool:
    """Return True if config_path has a top-level ENVIRONMENTS assignment.

    Uses ast.parse — never executes the file.  SyntaxError propagates so the
    caller can surface it (ADR #38); OSError (unreadable file) returns False.

    Recognises plain assignment (``ENVIRONMENTS = ...``), annotated assignment
    (``ENVIRONMENTS: dict = ...``), and tuple unpacking (``X, ENVIRONMENTS = ...``).
    """
    try:
        source = config_path.read_text(encoding="utf-8")
    except OSError:  # pragma: no cover -- file exists but is unreadable; requires OS-level permission manipulation to test
        return False
    tree = ast.parse(source, filename=str(config_path))

    def _names_environments(node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id == "ENVIRONMENTS"
        if isinstance(node, ast.Tuple):
            return any(isinstance(elt, ast.Name) and elt.id == "ENVIRONMENTS" for elt in node.elts)
        return False

    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(_names_environments(t) for t in node.targets):
                return True
        elif isinstance(node, ast.AnnAssign):
            if _names_environments(node.target):
                return True
    return False


def _exec_config_module(config_path: Path):
    """Import a ``config.py`` file as a module.

    Raises on failure (the caller decides how loud to be) and never returns a
    half-initialised module. Guarding the ``spec``/``loader`` ``None`` case keeps
    a missing or unreadable file from failing with an opaque ``AttributeError``.
    """
    spec = importlib.util.spec_from_file_location("_polyris_config", config_path)
    if spec is None or spec.loader is None:  # pragma: no cover -- spec_from_file_location only returns None for pathological paths; guarded for a clear error rather than an opaque AttributeError
        raise ImportError(f"cannot load module spec for {config_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ConfigError(Exception):
    """A config.py the user pointed at cannot be used (ADR #134).

    The command stops with the reason instead of going on without the config,
    which would deploy with the default AWS credentials to whatever platform
    they reach.
    """


def _find_project_config() -> Optional[Path]:
    """Find config.py in current directory or parents.

    Uses ast.parse to check for ENVIRONMENTS — never executes files during
    discovery.  Stops walking at a project boundary (.git, pyproject.toml) so
    unrelated config.py files above the project root are never read.

    POLYRIS_CONFIG names the file instead of the walk; it must exist and assign
    ENVIRONMENTS. A named file that cannot be used, or a config.py on the walk
    that does not parse, raises ConfigError (ADR #134). Without either, there
    is no config and the result is None.
    """
    env_path = os.environ.get("POLYRIS_CONFIG")
    if env_path:
        p = Path(env_path)
        if not p.is_file():
            raise ConfigError(f"POLYRIS_CONFIG={env_path} does not exist. "
                              "Point it at your config.py, or unset it.")
        try:
            if not _has_environments_assignment(p):
                raise ConfigError(f"POLYRIS_CONFIG={p} assigns no ENVIRONMENTS, so it is not a polyris config.py.")
        except SyntaxError as e:
            raise ConfigError(f"POLYRIS_CONFIG={p} does not parse: {e}") from e
        return p

    current = Path.cwd()
    for directory in [current, *current.parents]:
        config_path = directory / "config.py"
        if config_path.exists():
            try:
                if _has_environments_assignment(config_path):
                    return config_path
            except SyntaxError as e:
                raise ConfigError(f"{config_path} does not parse: {e}. Fix it, "
                                  "or set POLYRIS_CONFIG to the config.py you mean.") from e
        # Stop at project boundary — don't read files outside this project
        if (directory / ".git").exists() or (directory / "pyproject.toml").exists():
            break
    return None


def _load_project_config() -> Dict[str, Any]:
    """Load ENVIRONMENTS from config.py."""
    config_path = _find_project_config()
    if not config_path:
        return {}

    try:
        mod = _exec_config_module(config_path)
    except Exception as e:
        # _find_project_config only parsed the file; running it can still fail (an import,
        # a NameError). Going on with defaults would deploy elsewhere (ADR #134).
        raise ConfigError(f"{config_path} failed to load: {type(e).__name__}: {e}") from e
    return {
        "environments": getattr(mod, "ENVIRONMENTS", {}),
        "default_stage": getattr(mod, "DEFAULT_STAGE", "dev"),
    }


class _RolesDict(dict):
    """Dictionary for roles with environment variable override support."""

    def __getitem__(self, key: str) -> str:
        env_var = f"POLYRIS_ROLE_{key.upper()}"
        env_value = os.environ.get(env_var)
        if env_value:
            return env_value
        if key in self.keys():
            return super().__getitem__(key)
        raise KeyError(
            f"Role '{key}' not configured.\n"
            f"Set {env_var} env var, or add to config.py:\n"
            f"  ENVIRONMENTS = {{\n"
            f"      \"<stage>\": {{\n"
            f"          \"roles\": {{\"{key}\": \"arn:aws:iam::ACCOUNT:role/ROLE_NAME\"}}\n"
            f"      }}\n"
            f"  }}"
        )

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        env_var = f"POLYRIS_ROLE_{key.upper()}"
        if os.environ.get(env_var):
            return True
        return super().__contains__(key)

    def get(self, key: Any, default: Any = None) -> Any:  # match dict/Mapping LSP
        try:
            return self[key]
        except KeyError:
            return default


class PolyrisConfig:
    """
    Central configuration for polyris.

    Reads from config.py ENVIRONMENTS dict with env var overrides.

    Attributes:
        namespace: Project namespace for resource naming
        stage: Deployment stage (dev, prod, etc.)
        region: AWS region
        profile: AWS profile (optional)
        roles: Dictionary of cross-account role ARNs
    """

    _instance = None
    _loaded = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if not hasattr(self, "_environments"):
            self._environments: Dict[str, Any] = {}
            self._default_stage: str = "dev"

    def _ensure_loaded(self) -> None:
        if not PolyrisConfig._loaded:
            self._load()
            PolyrisConfig._loaded = True

    def _load(self) -> None:
        project = _load_project_config()
        self._environments = project.get("environments", {})
        self._default_stage = project.get("default_stage", "dev")

    def _env_config(self, stage: Optional[str] = None) -> Dict[str, Any]:
        """Get config for a specific stage."""
        self._ensure_loaded()
        s = stage or self.stage
        return self._environments.get(s, {})

    @property
    def namespace(self) -> str:
        env_value = os.environ.get("POLYRIS_NAMESPACE")
        if env_value:
            return env_value
        return self._env_config().get("namespace", "polyris")

    @property
    def stage(self) -> str:
        env_value = os.environ.get("POLYRIS_STAGE")
        if env_value:
            return env_value
        self._ensure_loaded()
        return self._default_stage

    @property
    def region(self) -> str:
        env_value = os.environ.get("POLYRIS_REGION") or os.environ.get("AWS_REGION")
        if env_value:
            return env_value
        return self._env_config().get("region", "us-east-1")

    @property
    def profile(self) -> Optional[str]:
        env_value = os.environ.get("POLYRIS_PROFILE") or os.environ.get("AWS_PROFILE")
        if env_value:
            return env_value
        return self._env_config().get("profile", None)

    @property
    def stack_name(self) -> Optional[str]:
        env_value = os.environ.get("POLYRIS_STACK") or os.environ.get("POLYRIS_STACK_NAME")
        if env_value:
            return env_value
        return self._env_config().get("stack_name", None)

    @property
    def roles(self) -> _RolesDict:
        return _RolesDict(self._env_config().get("roles", {}))

    def for_stage(self, stage: str) -> "_StageConfig":  # duck-typed config view
        """Get config view for a specific stage (used by polyris-deploy --stage)."""
        view = _StageConfig(self, stage)
        return view

    def get(self, key: str, default: Any = None) -> Any:
        env_var = f"POLYRIS_{key.upper()}"
        env_value = os.environ.get(env_var)
        if env_value:
            return env_value
        return self._env_config().get(key, default)

    def reload(self) -> None:
        self._load()
        PolyrisConfig._loaded = True

    def reset(self) -> None:
        PolyrisConfig._loaded = False
        self._environments = {}
        self._default_stage = "dev"


class _StageConfig:
    """Config view for a specific stage — used by polyris-deploy --stage."""

    def __init__(self, parent: PolyrisConfig, stage: str):
        self._parent = parent
        self._stage = stage

    def check(self) -> None:
        """Raise ConfigError when config.py names its stages and this is none of them."""
        self._env_config()

    def _env_config(self) -> Dict[str, Any]:
        # polyris-deploy --stage reads only this view; nothing else may have loaded config.py yet.
        self._parent._ensure_loaded()
        envs = self._parent._environments
        if envs and self._stage not in envs:
            configured = sorted(envs.keys())
            raise ConfigError(
                f"Unknown stage {self._stage!r}. "
                f"Configured stages: {configured}. "
                f"Check --stage or DEFAULT_STAGE in config.py."
            )
        return envs.get(self._stage, {})

    @property
    def namespace(self) -> str:
        return os.environ.get("POLYRIS_NAMESPACE") or self._env_config().get("namespace", "polyris")

    @property
    def stage(self) -> str:
        return self._stage

    @property
    def region(self) -> str:
        return (os.environ.get("POLYRIS_REGION") or os.environ.get("AWS_REGION")
                or self._env_config().get("region", "us-east-1"))

    @property
    def profile(self) -> Optional[str]:
        return (os.environ.get("POLYRIS_PROFILE") or os.environ.get("AWS_PROFILE")
                or self._env_config().get("profile", None))

    @property
    def stack_name(self) -> Optional[str]:
        return (os.environ.get("POLYRIS_STACK") or os.environ.get("POLYRIS_STACK_NAME")
                or self._env_config().get("stack_name", None))

    @property
    def roles(self) -> _RolesDict:
        return _RolesDict(self._env_config().get("roles", {}))

    def get(self, key: str, default: Any = None) -> Any:
        env_var = f"POLYRIS_{key.upper()}"
        return os.environ.get(env_var) or self._env_config().get(key, default)


# Singleton instance
config = PolyrisConfig()


def use_stage(stage: Optional[str]) -> None:
    """Make the stage of the deploy the stage of the pipeline files this process runs.

    ``polyris-deploy`` deploys to ``--stage``, or else to the ``DEFAULT_STAGE`` of the project's
    config.py, and a pipeline file reads its own stage from ``POLYRIS_STAGE`` (``config.stage``,
    or ``os.environ`` as the file ``polyris-init`` writes does). They must agree, or a deploy to
    prod carries the ARNs a file picks for another stage. The command calls this before it runs a
    pipeline file, and a folder's process of ``--all`` before it runs its folder's files
    (``polyris.folder_process``). Without either, the stage comes from the platform stack after
    the file has run, and ``polyris-deploy`` says so.
    """
    if stage:
        os.environ["POLYRIS_STAGE"] = stage
    elif not os.environ.get("POLYRIS_STAGE") and _find_project_config() is not None:
        os.environ["POLYRIS_STAGE"] = config.stage
