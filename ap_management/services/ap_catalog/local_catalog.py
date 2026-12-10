import logging
from pathlib import Path
from typing import List, Optional

from moma_management.domain.analytical_pattern import AnalyticalPattern

# from sentence_transformers import SentenceTransformer
from .catalog import APCatalog

logger = logging.getLogger(__name__)


class LocalAPCatalog(APCatalog):

    def __init__(self, directory: Path, *, model_name: str = "all-MiniLM-L6-v2"):
        self.catalog: List[AnalyticalPattern] = []
        for path in sorted(directory.glob("*.json")):
            try:
                ap = AnalyticalPattern.model_validate_json(path.read_text())
                self.catalog.append(ap)
            except Exception as e:
                logger.warning("Skipping %s: %s", path.name, e)
        # self._model = SentenceTransformer(model_name)

    async def search(self, task: str) -> List[AnalyticalPattern]:
        """
        Search for Analytical Patterns that match the given task.
        """
        # task_embedding = self._model.encode(task, convert_to_numpy=True)
        return self.catalog

    async def get(self, id: str) -> AnalyticalPattern:
        """
        Retrieve an Analytical Pattern by its ID.
        """
        ap = await self.find(id)
        if ap is None:
            raise ValueError(f"AP with id {id} not found")
        return ap

    async def find(self, id: str) -> Optional[AnalyticalPattern]:
        for ap in self.catalog:
            if str(ap.root.id) == id:
                # A copy: the composer edits the AP it is given, which must not change the
                # catalog's own (moma hands out a fresh one on every request).
                return ap.model_copy(deep=True)
        return None

    async def save(self, ap: AnalyticalPattern) -> None:
        """In memory only: the catalog is read from files and never written back."""
        self.catalog.append(ap.model_copy(deep=True))
