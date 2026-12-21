from __future__ import annotations

import logging
import time
from uuid import UUID

from config import Settings
from elastic import ElasticsearchLoader
from postgres import Cursor, Entity, PostgresExtractor
from state import JsonFileStorage, State
from transform import DataTransformer

logger = logging.getLogger(__name__)


class ETLService:
    entities: tuple[Entity, ...] = ("film_work", "person", "genre")

    def __init__(
        self,
        *,
        extractor: PostgresExtractor,
        transformer: DataTransformer,
        loader: ElasticsearchLoader,
        state: State,
        batch_size: int,
    ) -> None:
        self.extractor = extractor
        self.transformer = transformer
        self.loader = loader
        self.state = state
        self.batch_size = batch_size

    def process_entity(self, entity: Entity) -> int:
        processed = 0
        while True:
            cursor = Cursor.from_state(self.state.get_state(entity))
            changed = self.extractor.fetch_changed(
                entity,
                cursor,
                self.batch_size,
            )
            if not changed:
                return processed

            source_ids = [record.id for record in changed]
            related_cursor = UUID(int=0)
            while True:
                film_ids = self.extractor.fetch_related_film_ids(
                    entity,
                    source_ids,
                    related_cursor,
                    self.batch_size,
                )
                if not film_ids:
                    break

                rows = self.extractor.fetch_movies(film_ids)
                documents = self.transformer.transform_many(rows)
                self.loader.load(documents)
                related_cursor = film_ids[-1]

            self.state.set_state(entity, changed[-1].to_state())
            processed += len(changed)
            logger.info(
                "Processed %d changed %s records",
                len(changed),
                entity,
            )

    def run_once(self) -> int:
        return sum(self.process_entity(entity) for entity in self.entities)

    def run_forever(self, poll_interval: float) -> None:
        self.loader.ensure_index(self.state.reset)
        while True:
            if self.run_once() == 0:
                time.sleep(poll_interval)


def build_service(settings: Settings) -> ETLService:
    return ETLService(
        extractor=PostgresExtractor(settings.postgres_parameters()),
        transformer=DataTransformer(),
        loader=ElasticsearchLoader(
            settings.elasticsearch_url,
            timeout=settings.elasticsearch_request_timeout,
        ),
        state=State(JsonFileStorage(settings.state_file)),
        batch_size=settings.batch_size,
    )


def main() -> None:
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    service = build_service(settings)
    try:
        service.run_forever(settings.poll_interval)
    finally:
        service.extractor.close()
        service.loader.close()


if __name__ == "__main__":
    main()
