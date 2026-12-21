"""Run inside the disposable ETL container with a separate test index."""

import unittest
from datetime import date, datetime
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

from elastic import BulkLoadError, ConnectionTimeout, ElasticsearchLoader
from main import ETLService
from postgres import Cursor
from state import JsonFileStorage, State
from transform import DataTransformer


class ETLTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = State(JsonFileStorage(f"{tmp.name}/cursor.json"))
        self.loader = ElasticsearchLoader(
            "http://elasticsearch:9200", timeout=5, index="test_etl"
        )
        self.addCleanup(self.loader.close)
        self.cursor = Cursor(datetime(2024, 1, 1), UUID(int=42))
        self.row = {
            "id": self.cursor.id,
            "title": "Replay",
            "creation_date": date(2001, 1, 2),
        }

    def test_upgrade_backfills_once_and_replay_replaces_document(self):
        indices = self.loader.client.indices
        indices.create(
            index="test_etl", mappings={"properties": {"id": {"type": "keyword"}}}
        )
        self.addCleanup(indices.delete, index="test_etl")
        self.state.set_state("film_work", self.cursor.to_state())
        self.loader.ensure_index(self.state.reset)
        self.assertIsNone(self.state.get_state("film_work"))
        self.state.set_state("film_work", self.cursor.to_state())
        self.loader.ensure_index(self.state.reset)
        self.assertEqual(self.state.get_state("film_work"), self.cursor.to_state())

        for title in ("Original", "Updated", "Updated"):
            doc = DataTransformer().transform({**self.row, "title": title})
            self.loader.load([doc], refresh=True)
        result = self.loader.client.search(index="test_etl")["hits"]
        self.assertEqual(result["total"]["value"], 1)
        self.assertEqual(result["hits"][0]["_source"], doc)
        self.assertEqual(doc["creation_date"], "2001-01-02")

    def test_rejected_batch_keeps_checkpoint_and_retries_same_ids(self):
        source = Mock()
        source.fetch_changed.side_effect = [[self.cursor], [self.cursor], []]
        source.fetch_related_film_ids.side_effect = [
            [self.cursor.id],
            [self.cursor.id],
            [],
        ]
        source.fetch_movies.return_value = [self.row]
        service = ETLService(
            extractor=source,
            transformer=DataTransformer(),
            loader=self.loader,
            state=self.state,
            batch_size=1,
        )
        rejected = {
            "errors": True,
            "items": [{"index": {"error": {"type": "bad_mapping"}}}],
        }
        with (
            patch.object(
                self.loader.client,
                "bulk",
                side_effect=[rejected, ConnectionTimeout("timeout"), {"errors": False}],
            ) as bulk,
            patch("retry.time.sleep") as sleep,
        ):
            with self.assertRaises(BulkLoadError):
                service.process_entity("film_work")
            self.assertIsNone(self.state.get_state("film_work"))
            self.assertEqual(service.process_entity("film_work"), 1)
            self.assertEqual(self.state.get_state("film_work"), self.cursor.to_state())
            self.assertEqual(bulk.call_args_list, [bulk.call_args] * 3)
            sleep.assert_called_once_with(0.1)

    def test_state_write_failure_keeps_previous_cursor(self):
        self.state.set_state("film_work", self.cursor.to_state())
        with patch.object(
            self.state.storage, "save_state", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                self.state.set_state("film_work", Cursor.initial().to_state())
        self.assertEqual(self.state.get_state("film_work"), self.cursor.to_state())
        self.assertEqual(
            self.state.storage.retrieve_state()["film_work"], self.cursor.to_state()
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
