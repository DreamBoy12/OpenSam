"""Local operator's project selection, shared by desktop and IM receivers."""

import os
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .deepseek_provider import LoopError


class WorkspaceChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(max_length=4096)
    revision: int = Field(ge=0)


def canonical_directory(value):
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError
        path = path.resolve(strict=True)
        if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
            raise ValueError
    except (OSError, RuntimeError, ValueError):
        raise ValueError("请选择本机可读取的项目文件夹。") from None
    return str(path)


def read_choice(db):
    row = db.execute("SELECT path, revision FROM cybersam_project_workspace WHERE id=1").fetchone()
    return WorkspaceChoice(path=row[0], revision=row[1]) if row else WorkspaceChoice(path="", revision=0)


def workspace_choice(store, *, for_execution=False):
    with store.connect() as db:
        choice = read_choice(db)
    if for_execution and choice.path:
        try:
            if canonical_directory(choice.path) != choice.path:
                raise ValueError
        except ValueError:
            raise LoopError("选定的项目工作区已移动或无法读取。请在 OpenSam 设置中重新选择。") from None
    return choice


def mount_project_workspace(app, store, on_change=None):
    @app.get("/project-workspace")
    def get_workspace():
        return workspace_choice(store)

    @app.put("/project-workspace")
    def set_workspace(choice: WorkspaceChoice):
        try:
            path = canonical_directory(choice.path) if choice.path else ""
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            selected = read_choice(db)
            current, revision = selected.path, selected.revision
            if choice.revision != revision:
                raise HTTPException(409, "工作区已在另一窗口变更，请重新读取。")
            if current != path:
                revision += 1
                db.execute("INSERT OR REPLACE INTO cybersam_project_workspace VALUES (1,?,?)", (path, revision))
        if current != path and on_change:
            on_change()
        return WorkspaceChoice(path=path, revision=revision)
