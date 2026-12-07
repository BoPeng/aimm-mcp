"""What the tools work on: the config files, and the store of each tenant's evaluations.

- ``FileBackend`` (stdio mode): the base config, and the file being edited. It opens the store
  the engine would (the SQLite database next to the base config by default) to read the
  evaluations, without building an engine: nothing is scheduled or searched.
- ``EngineBackend`` (HTTP mode): a running engine, its tenants and their stores. A saved
  change reaches it at once (``Engine.sync``), as the web UI's saves do.
"""

from __future__ import annotations

import sys
import threading
from dataclasses import dataclass, field
from logging import Logger
from pathlib import Path
from typing import Any, Dict, List, Mapping

from aimm_core.cli import account_name
from aimm_core.engine import (
    DEFAULT_TENANT,
    Engine,
    FileSource,
    TenantData,
    monitor_settings,
    tenant_config_data,
)
from aimm_core.engine.pipeline import separate_types
from aimm_core.marketplaces import marketplace_type, supported_marketplaces
from aimm_core.store import (
    Store,
    StoreScope,
    environment_storage,
    open_storage,
    storage_section,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

__all__ = ["Backend", "EngineBackend", "FileBackend", "TenantView"]


@dataclass
class TenantView:
    """What the read tools need of a tenant."""

    name: str
    store: StoreScope
    # how many days evaluations are kept (None: the default)
    days: float | None = None
    # the marketplace types whose listings the digest shows apart
    separate: List[str] = field(default_factory=list)


class Backend:
    """See the module's documentation."""

    base: Path
    engine: Engine | None = None
    # the user's own file over the base (--config); then the base is only read
    layer: Path | None = None

    def tenant_files(self: "Backend") -> Dict[str, Path]:
        """The tenants that have a file of their own, by name."""
        raise NotImplementedError

    def tenants(self: "Backend") -> Dict[str, TenantView]:
        """The tenants whose evaluations can be read, by name."""
        raise NotImplementedError

    def saved(self: "Backend") -> None:
        """A config file was saved."""

    def close(self: "Backend") -> None:
        """Release the store."""


def _read_toml(path: Path) -> Dict[str, Any]:
    try:
        return tomllib.loads(path.read_text("utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


class FileBackend(Backend):
    """The base config and one file (the base itself, or a tenant's file over it)."""

    def __init__(
        self: "FileBackend",
        base: Path,
        file: Path | None = None,
        logger: Logger | None = None,
        layer: Path | None = None,
    ) -> None:
        self.base = base
        self.file = None if file is None or file == base else file
        self.layer = None if layer == base else layer
        self.logger = logger
        self._store: Store | None = None
        self._lock = threading.Lock()

    @property
    def tenant(self: "FileBackend") -> str:
        mine = self.file or self.layer
        return DEFAULT_TENANT if mine is None else mine.stem

    def tenant_files(self: "FileBackend") -> Dict[str, Path]:
        return {} if self.file is None else {self.tenant: self.file}

    def _open_store(self: "FileBackend", base: Mapping[str, Any]) -> Store | None:
        """The store of ``base`` (with your file over it), as the engine opens it.

        None if there is none yet.
        """
        sections = base.get("storage") or {}
        configs = [storage_section(name, values) for name, values in sections.items()]
        configs = [c for c in configs if c.enabled is not False]
        if len(configs) > 1:
            raise ValueError("The base config has several storage sections: aimm uses one.")
        # as the engine chooses: the config's section, else what the environment sets up
        config = configs[0] if configs else environment_storage(self.logger)
        # the database of the account (--config's name), as aimm run names it
        default = self.base.parent / f"{account_name(self.layer)}.db"
        path = getattr(config, "path", None)
        if isinstance(path, str) and not Path(path).expanduser().is_absolute():
            config.path = str(self.base.parent / path)  # type: ignore[union-attr]
        if config is None and not default.exists():
            return None  # aimm has not run yet: nothing to read, and no database to make
        return open_storage(config, defaults={"path": str(default)})

    def _engine_base(self: "FileBackend") -> Dict[str, Any]:
        """What the engine takes as its base: config.toml, with your file (``--config``) over it."""
        base = _read_toml(self.base)
        if self.layer is None:
            return base
        return tenant_config_data(base, TenantData(_read_toml(self.layer)))

    def tenants(self: "FileBackend") -> Dict[str, TenantView]:
        base = self._engine_base()
        with self._lock:
            if self._store is None:
                self._store = self._open_store(base)
        if self._store is None:
            return {}
        own = _read_toml(self.file) if self.file is not None else {}
        data = tenant_config_data(base, TenantData(own))
        try:
            days = monitor_settings(base).evaluation_history_days
        except ValueError:
            days = None
        markets = data.get("marketplace") or {}
        types = {marketplace_type(n, v) for n, v in markets.items() if isinstance(v, dict)}
        separate = sorted(
            t
            for t in types
            if t in supported_marketplaces and supported_marketplaces[t].display_separately
        )
        name = self.tenant
        return {name: TenantView(name, self._store.scope(name), days, separate)}

    def close(self: "FileBackend") -> None:
        with self._lock:
            if self._store is not None:
                self._store.close()
                self._store = None


class EngineBackend(Backend):
    """A running engine (of a ``FileSource``, to edit its files)."""

    def __init__(self: "EngineBackend", engine: Engine, logger: Logger | None = None) -> None:
        self.engine = engine
        self.logger = logger or engine.logger
        source = engine.source
        if not isinstance(source, FileSource) or source.base_path is None:
            raise ValueError("aimm-mcp edits config files: the engine's source must be files.")
        self.source = source
        self.base = Path(source.base_path)
        self.layer = None if source.layer_path is None else Path(source.layer_path)

    def tenant_files(self: "EngineBackend") -> Dict[str, Path]:
        return {Path(p).stem: Path(p) for p in self.source.tenant_paths}

    def tenants(self: "EngineBackend") -> Dict[str, TenantView]:
        assert self.engine is not None
        return {
            name: TenantView(name, t.store, t.days, separate_types(t))
            for name, t in self.engine.tenants.items()
        }

    def saved(self: "EngineBackend") -> None:
        """Have the engine read the files now, rather than at its next poll."""
        assert self.engine is not None
        try:
            self.engine.sync()
        except Exception as e:
            self.logger.error(f"[Config] {e}")
