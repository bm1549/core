"""Fixtures for the Datadog integration tests."""

from collections.abc import Generator
from dataclasses import dataclass, field
import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from homeassistant.components.datadog import apm


@dataclass
class FakeDdtrace:
    """A stand-in for ddtrace that records how it was imported."""

    tracer: MagicMock = field(default_factory=MagicMock)
    profiler_cls: MagicMock = field(default_factory=MagicMock)
    imported: list[str] = field(default_factory=list)
    env_at_import: dict[str, str] = field(default_factory=dict)


class _FakeDdtraceFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Serve the fake ddtrace modules only when they are imported."""

    def __init__(self, fake: FakeDdtrace) -> None:
        self._fake = fake
        trace = ModuleType("ddtrace.trace")
        trace.tracer = fake.tracer
        profiling = ModuleType("ddtrace.profiling")
        profiling.Profiler = fake.profiler_cls
        package = ModuleType("ddtrace")
        package.__path__ = []
        self._modules = {
            "ddtrace": package,
            "ddtrace.auto": ModuleType("ddtrace.auto"),
            "ddtrace.trace": trace,
            "ddtrace.profiling": profiling,
        }

    def find_spec(
        self, fullname: str, path: object, target: object = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname not in self._modules:
            return None
        return importlib.util.spec_from_loader(
            fullname, self, is_package=fullname == "ddtrace"
        )

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType:
        return self._modules[spec.name]

    def exec_module(self, module: ModuleType) -> None:
        self._fake.imported.append(module.__name__)
        if module.__name__ == "ddtrace.auto":
            self._fake.env_at_import = {
                key: value for key, value in os.environ.items() if key.startswith("DD_")
            }


@pytest.fixture
def fake_ddtrace() -> Generator[FakeDdtrace]:
    """Make `import ddtrace...` load a fake, with a clean environment and state."""
    fake = FakeDdtrace()
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("DD_")}
    with (
        patch.dict(sys.modules),
        patch.dict(os.environ, clean_env, clear=True),
        patch.object(sys, "meta_path", [_FakeDdtraceFinder(fake), *sys.meta_path]),
        patch.dict(apm._loaded, clear=True),
    ):
        for name in [m for m in sys.modules if m.split(".")[0] == "ddtrace"]:
            del sys.modules[name]
        yield fake
