"""MongoDB MetaKB driver package (parallel to flat mysql.py / postgres.py modules)."""

from metakb.drivers.mongo.connection import (
    MongoWarehouseHandle,
    MongoWarehousePoolAdapter,
    build_mongo_client,
    wrap_pool_for_metakb,
)
from metakb.drivers.mongo.driver import MongoDriver
from metakb.drivers.mongo.sampling import (
    flatten_mongo_fields,
    is_system_collection,
    sample_collection_field_map,
)

__all__ = [
    "MongoDriver",
    "MongoWarehouseHandle",
    "MongoWarehousePoolAdapter",
    "build_mongo_client",
    "wrap_pool_for_metakb",
    "flatten_mongo_fields",
    "is_system_collection",
    "sample_collection_field_map",
]
