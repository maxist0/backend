"""The `Module` contract."""

import dataclasses

import pytest
from fastapi import APIRouter

from app.core import Module


def test_module_defaults() -> None:
    router = APIRouter()

    module = Module(name="items", router=router)

    assert module.router is router
    assert (module.models, module.tasks, module.admin, module.user_data) == (
        None,
        None,
        None,
        None,
    )
    assert module.can_disable is True
    assert (module.permissions, module.flags, module.topics) == ((), (), ())
    assert (module.audit_failures, module.entities, module.audit_refs) == ((), (), ())


def test_module_is_frozen() -> None:
    module = Module(name="items", router=APIRouter())

    with pytest.raises(dataclasses.FrozenInstanceError):
        module.name = "other"  # ty: ignore[invalid-assignment]  # the test proves the field is read-only
