"""Add finished mutations tables to the variants collection of the seed.

Run in the server pod with ``manage.py shell`` after ``seed_tables.py``, from
a directory that holds ``seed_variants.json`` (written by ``seed_tables.py``)
and ``mutations_table.tsv``.

A mutations table needs a VCF file annotated by snpEff, and snpEff needs a
genome database too large for a seed. So the script creates, for each pair of
uploaded VCF and BAM files, a finished snpEff data object without files, and a
finished mutations table that serves ``mutations_table.tsv``, an output of the
resolwe-bio tests (``rnaseq_variantcalling/output/mutations.tsv``). Both use
the deployed processes, so VariantTables reads them through the same schemas
as real results.
"""

import json
import shutil
from pathlib import Path

from django.db import transaction
from resolwe.flow.models import Data, Process
from resolwe.storage.connectors import connectors
from resolwe.storage.models import FileStorage, ReferencedPath, StorageLocation

#: The data connector of the local deploy (GENESIS_STORAGE_CONNECTORS).
CONNECTOR = "local"
TABLE_FILE = "mutations_table.tsv"

seed = json.loads(Path("seed_variants.json").read_text())
table = Path(TABLE_FILE)


def latest_process(slug: str) -> Process:
    """Return the newest version of the process ``slug``."""
    process = Process.objects.filter(slug=slug).order_by("-version").first()
    if process is None:
        raise LookupError(f"Process {slug} is not registered.")
    return process


def add_file(data: Data, path: Path):
    """Store ``path`` as the only file of ``data``."""
    file_storage = FileStorage.objects.create()
    location = StorageLocation.objects.create(
        file_storage=file_storage,
        url=str(file_storage.id),
        status=StorageLocation.STATUS_DONE,
        connector_name=CONNECTOR,
    )
    file_storage.data.add(data)
    ReferencedPath.objects.create(path=path.name).storage_locations.add(location)
    target = connectors[CONNECTOR].base_path / location.url
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(path, target / path.name)


snpeff = latest_process("snpeff")
mutations_table = latest_process("mutations-table")

for pair in seed["pairs"]:
    variants = Data.objects.get(pk=pair["variants"])
    with transaction.atomic():
        annotated = Data.objects.create(
            name=f"{variants.name} (snpEff)",
            process=snpeff,
            contributor=variants.contributor,
            input={"variants": variants.id},
            status=Data.STATUS_DONE,
            collection=variants.collection,
            entity=variants.entity,
        )
        table_data = Data.objects.create(
            name=f"{variants.entity.name}_mutations",
            process=mutations_table,
            contributor=variants.contributor,
            input={
                "variants": annotated.id,
                "bam": pair["bam"],
                "mutations": seed["mutations"],
            },
            status=Data.STATUS_DONE,
            collection=variants.collection,
            entity=variants.entity,
        )
        add_file(table_data, table)
        table_data.output = {
            "tsv": {"file": TABLE_FILE},
            "genes": seed["mutations"],
            "species": seed["species"],
            "build": seed["build"],
        }
        table_data.save(update_fields=["output"])
    print(f"Created mutations table {table_data.id} in sample {variants.entity.id}.")
