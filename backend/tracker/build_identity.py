"""Identity of the running application, independent of the observed repositories."""
import re
import tomllib
from importlib.metadata import version
from pathlib import Path

from pydantic import BaseModel


class BuildIdentity(BaseModel):
    version: str
    source_revision: str | None


def read(backend: Path) -> BuildIdentity:
    project = backend / 'pyproject.toml'
    app_version = (tomllib.loads(project.read_text())['project']['version']
                   if project.is_file() else version('openruyi-tracker'))
    revision_file = backend / 'source-revision'
    revision = revision_file.read_text().strip() if revision_file.is_file() else ''
    return BuildIdentity(version=app_version,
                         source_revision=revision if re.fullmatch('[0-9a-f]{40}', revision) else None)
