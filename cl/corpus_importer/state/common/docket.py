"""Base merger for scraped state dockets, with their parties and entries."""

import logging
import operator
from collections.abc import Callable, Generator, Sequence
from datetime import date
from typing import Any, ClassVar, override

from django.db.models import ForeignObjectRel, Manager, Model
from django.db.models.fields.files import FieldFile
from juriscraper.state.docket import (
    Docket as ScrapeDocket,
)
from juriscraper.state.docket import DocketEntry as ScrapeDocketEntry
from juriscraper.state.docket import Party as ScrapeParty
from zoneinfo import __name__

from cl.corpus_importer.state.common.docket_entry import DocketEntryMerger
from cl.corpus_importer.state.common.party import PartyMerger, PartyTypeMerger
from cl.corpus_importer.state.merger import (
    Database,
    Fn,
    Lookup,
    ManyStrategy,
    ManyToManyRelation,
    Merger,
    MergerConfig,
    MergerState,
    OneToManyRelation,
    Params,
    Scrape,
)
from cl.corpus_importer.state.merger.base import MergeTree
from cl.corpus_importer.state.merger.match import MatchGroup
from cl.corpus_importer.state.merger.parameters import Existing
from cl.lib.model_helpers import file_fields
from cl.people_db.models import Party
from cl.search.models import Docket

logger = logging.getLogger(__name__)


def add_scraper_source(db: int | None) -> int:
    """Add the scraper to a docket's stored source.

    A missing source is treated as 0. Sources that already include the
    scraper are kept as they are.
    """
    if not db:
        db = 0
    if db in Docket.NON_SCRAPER_SOURCES():
        return db + Docket.SCRAPER
    return db


def _docket_parties[PType: ScrapeParty[Any]](
    docket: ScrapeDocket[Any, Any, PType], params: Any
) -> Sequence[PType]:
    return docket.parties


def _docket_entries[EType: ScrapeDocketEntry[Any]](
    docket: ScrapeDocket[Any, EType, Any], params: Any
) -> Sequence[EType]:
    return docket.entries


def PartyRelation(
    merger: type[Merger[Any, Any, Any]] = PartyMerger,
    *,
    party_type: type[Merger[Any, Any, Any]] = PartyTypeMerger,
    transform: Callable[[Any, Any], Sequence[Any]] = _docket_parties,
) -> Sequence[Party]:
    """Merge a docket's parties.

    A re-scrape with no parties (or a party with no representatives) keeps the
    existing links and roles.
    """
    return ManyToManyRelation(
        merger,
        Fn(transform)(Scrape(Any), Params(Any)),
        party_type,
        strategy=ManyStrategy.DISASSOCIATE,
    )


def DocketEntryRelation(
    merger: type[Merger[Any, Any, Any]] = DocketEntryMerger,
    *,
    transform: Callable[[Any, Any], Sequence[Any]] = _docket_entries,
    strategy: ManyStrategy = ManyStrategy.APPEND,
) -> list[Any]:
    """Declare a docket's entries as a one-to-many relation.

    Defaults to merging the scraped docket's entries and appending them to
    the docket's existing entries. Entries resolve the party that filed them
    against the docket's parties, so those are merged first.
    """
    return OneToManyRelation(
        merger,
        Fn(transform)(Scrape(Any), Params(Any)),
        strategy=strategy,
        after=["parties"],
    )


class DocketMerger[DType: ScrapeDocket[Any, Any, Any], ParamType](
    Merger[DType, ParamType, Docket], abstract=True
):
    """Base merger for a scraped state docket into a ``Docket``.

    Merges the docket's names, number, filing date, source, and parties.
    """

    config: ClassVar[MergerConfig[Docket]] = MergerConfig(model=Docket)
    document_queries: Sequence[Callable[[Any], Generator[FieldFile]]]

    source: int = Fn(add_scraper_source)(Database(Docket.source))
    date_filed: date | None = Scrape(ScrapeDocket).date_filed
    case_name: str = Scrape(ScrapeDocket).case_name
    case_name_full: str = Scrape(ScrapeDocket).case_name_full
    case_name_short: str = Scrape(ScrapeDocket).case_name_short
    docket_number: str | None = Scrape(ScrapeDocket).docket_number
    docket_number_raw: str = Scrape(ScrapeDocket).docket_number
    parties: Sequence[Party] = PartyRelation()

    def __init_subclass__(cls, abstract: bool = False) -> None:
        super().__init_subclass__(abstract)

        if abstract:
            return

        def query_factory_factory[M: Model](
            model: type[M], id_key: str, files: tuple[str, ...]
        ) -> Callable[[Any], Generator[FieldFile]]:
            getters = [operator.attrgetter(f) for f in files]

            def query_factory(pk: Any) -> Generator[FieldFile]:
                return (
                    g(r)
                    for r in model.objects.filter(**{id_key: pk}).only(*files)
                    for g in getters
                )

            return query_factory

        queries: list[Callable[[Any], Generator[FieldFile]]] = []
        queue: list[tuple[list[str], MergeTree]] = [([], cls.tree())]
        while queue:
            base_path, (merger, tree) = queue.pop()
            if base_path:
                id_key = "__".join(base_path) + "_id"
            else:
                id_key = "id"
            ff = file_fields(merger.config.model)
            if ff:
                queries.append(
                    query_factory_factory(merger.config.model, id_key, ff)
                )
            for k, child_tree in tree.items():
                field = merger.config.registry.related[k].field
                if isinstance(field, ForeignObjectRel):
                    parent_name = field.field.name
                else:
                    if (remote := field.remote_field) is None:
                        logger.error("No remote field found for %r", field)
                        continue
                    parent_name = remote.name
                queue.append(([parent_name, *base_path], child_tree))

        cls.document_queries = queries

    def __init__(
        self,
        scrape: DType,
        *,
        params: ParamType,
        existing: Existing[Docket] = Lookup(),
        manager: Manager[Docket] | None = None,
        group: MatchGroup[Docket] | None = None,
    ):
        """Initialize the docket merger.

        Attributes:
            stored_files: Set of files stored by this docket or any of its descendant objects. Only populated on the update path.
        """
        super().__init__(
            scrape,
            params=params,
            existing=existing,
            manager=manager,
            group=group,
        )
        self.stored_files: set[FieldFile] = set()

    @classmethod
    def get_all_files(cls, root: Docket) -> set[FieldFile]:
        """Get all files stored by a docket or any of its descendants.

        Returns:
            Set of all files.
        """
        files = set()

        for q_f in cls.document_queries:
            files.update(q_f(root.pk))

        return files

    @override
    def update(
        self, state: MergerState.Update[DType, ParamType, Docket]
    ) -> MergerState.UpdateOutput[DType, ParamType, Docket]:
        self.stored_files = self.get_all_files(state.instance)
        return super().update(state)

    @override
    def complete(
        self, state: MergerState.Complete[DType, ParamType, Docket]
    ) -> MergerState.CompleteOutput[DType, ParamType, Docket]:
        # If there were no files to begin with, nothing has to be deleted
        if not self.stored_files:
            return state

        # HACK: This entire thing assumes that if nothing on the docket we just merged points to file A,
        # we can safely delete file A. This is not true as some docket entries on separate dockets can
        # point to the same file for instance. However, this has also not yet caused a problem, so we can
        # leave it be for now since a more robust solution will be very involved.
        current = self.get_all_files(state.output)
        for removed in self.stored_files - current:
            removed.delete(save=False)

        self.stored_files = set()

        return state
