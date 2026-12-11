"""The kill switch at a module's edges: its routes answer 503, its tasks do nothing."""

import asyncio
from types import ModuleType

import pytest
from fastapi import APIRouter, FastAPI
from prometheus_client import REGISTRY

from app.core import Module, task
from app.core.errors import problem_responses, register_error_handlers
from app.core.registry import Registry, build_registry, kill_switch_name
from app.core.runtime import (
    FlagRule,
    ModuleDisabledError,
    RuntimeSnapshot,
    install_runtime,
    module_guard,
)
from tests.helpers import log_events, new_test_client, reset_runtime

RAN: list[str] = []


@task(task_name="kill_switch_probe.work")
async def probe_work() -> str:
    """A task of the probe module `notes`."""
    RAN.append("notes")
    return "done"


@task(task_name="kill_switch_probe.core_work")
async def core_work() -> str:
    """A task no module declares, like the core's own."""
    RAN.append("core")
    return "done"


def _registry() -> Registry:
    tasks = ModuleType(__name__)  # the probe task's function lives in this file
    tasks.probe_work = probe_work  # type: ignore[attr-defined]  # a stand-in for a module's tasks.py
    return build_registry(
        [
            Module(name="notes", router=APIRouter(), tasks=tasks),
            Module(name="core_like", router=APIRouter(), can_disable=False),
        ]
    )


def _switched_off(*modules: str) -> RuntimeSnapshot:
    return RuntimeSnapshot(
        flags={kill_switch_name(m): FlagRule(enabled=False) for m in modules}
    )


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_runtime(monkeypatch)
    RAN.clear()


def _skipped(task_name: str) -> float:
    value = REGISTRY.get_sample_value(
        "tasks_skipped_module_disabled_total", {"task_name": task_name}
    )
    return value or 0.0


class TestTasks:
    def test_a_task_of_a_switched_off_module_does_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        install_runtime(_registry(), _switched_off("notes"))
        before = _skipped("kill_switch_probe.work")

        result = asyncio.run(probe_work.original_func())

        assert result is None
        assert RAN == []
        assert _skipped("kill_switch_probe.work") == before + 1
        [event] = log_events(caplog, "task.skipped_module_disabled")
        assert event["task_name"] == "kill_switch_probe.work"

    def test_it_runs_again_once_the_module_is_on(self) -> None:
        install_runtime(_registry(), _switched_off("notes"))
        asyncio.run(probe_work.original_func())
        install_runtime(_registry())

        assert asyncio.run(probe_work.original_func()) == "done"
        assert RAN == ["notes"]

    def test_a_core_task_always_runs(self) -> None:
        install_runtime(_registry(), _switched_off("notes"))

        assert asyncio.run(core_work.original_func()) == "done"

    def test_without_installed_runtime_every_task_runs(self) -> None:
        """A unit test may call a task without the process setup."""
        assert asyncio.run(probe_work.original_func()) == "done"


def _app() -> FastAPI:
    router = APIRouter(prefix="/notes")

    @router.get("/")
    async def list_notes() -> list[str]:  # pyright: ignore[reportUnusedFunction] - registered by the decorator
        return ["a note"]

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(
        router,
        dependencies=[module_guard("notes")],
        responses=problem_responses(ModuleDisabledError),
    )
    return app


class TestRoutes:
    def test_a_switched_off_module_answers_503_module_disabled(self) -> None:
        install_runtime(_registry(), _switched_off("notes"))

        r = new_test_client(_app()).get("/notes/")

        assert r.status_code == 503
        assert r.headers["content-type"] == "application/problem+json"
        assert r.json()["code"] == "module_disabled"
        assert "a note" not in r.text

    def test_a_module_that_is_on_answers_normally(self) -> None:
        install_runtime(_registry())

        r = new_test_client(_app()).get("/notes/")

        assert r.status_code == 200
        assert r.json() == ["a note"]

    def test_the_503_is_documented(self) -> None:
        responses = _app().openapi()["paths"]["/notes/"]["get"]["responses"]

        assert "`module_disabled`" in responses["503"]["description"]
