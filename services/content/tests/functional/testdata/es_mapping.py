ES_MAPPING = {
    "settings": {"number_of_shards": 1, "number_of_replicas": 0},
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "id": {"type": "keyword"},
            "title": {
                "type": "text",
                "fields": {"raw": {"type": "keyword"}},
            },
            "description": {"type": "text"},
            "imdb_rating": {"type": "float"},
        },
    },
}
