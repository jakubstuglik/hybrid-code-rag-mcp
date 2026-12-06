from shared.readers import (
    DelphiFileReader,
    SQLFileReader,
    DFMFileReader,
    DPROJFileReader,
    FR3Reader,
    READER_REGISTRY,
    get_reader,
    load_nodes_for_file,
)
from shared.manifest import compute_file_hash, get_source_files
from shared.embedding import get_embed_model
from shared.indexing import load_all_sources

# Public API of the package; these imports exist to re-export the names.
__all__ = [
    "DelphiFileReader",
    "SQLFileReader",
    "DFMFileReader",
    "DPROJFileReader",
    "FR3Reader",
    "READER_REGISTRY",
    "get_reader",
    "load_nodes_for_file",
    "compute_file_hash",
    "get_source_files",
    "get_embed_model",
    "load_all_sources",
]
