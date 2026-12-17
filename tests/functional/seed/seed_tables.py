"""Build the collections of the tables e2e tests on a local e2e cluster.

The E2E seed workflow runs this script on a cluster restored from the edge
snapshot, then ``seed_variants.py`` in the server pod, and saves the cluster as
the snapshot that the e2e tests restore. The processes run here, once, so the
tests only read their results.

``resdk-e2e-tables`` holds two samples, each with uploaded reads, an
expression and a MultiQC report of the reads. ``resdk-e2e-variants`` holds two
samples with an uploaded BAM and VCF file; ``seed_variants.py`` adds their
mutations tables. The regular e2e user can view both collections.

Usage: ``python seed_tables.py <variants JSON path>``. The script writes the
input of ``seed_variants.py`` to that path.
"""

import json
import os
import sys
import time

from resdk import Resolwe
from resdk.resources import Collection, Data, Sample

URL = os.environ["SERVER_URL"]
ADMIN_EMAIL = os.environ["ADMIN_EMAIL"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
USER_USERNAME = os.environ["USER_USERNAME"]

FILES = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "files")
)
SEED_FILES = os.path.join(FILES, "seed")

TABLES_COLLECTION = "resdk-e2e-tables"
VARIANTS_COLLECTION = "resdk-e2e-variants"
SAMPLES = ["sample_1", "sample_2"]
SPECIES = "Homo sapiens"
BUILD = "GRCh38"
#: Genes of the mutations tables; mutations_table.tsv has DDX11L1 variants.
MUTATIONS = ["DDX11L1"]

#: Seconds to wait for all processes of one step.
TIMEOUT = 1800


def wait_until_done(data_objects: list[Data]):
    """Wait until every data object is done; fail when one fails."""
    deadline = time.monotonic() + TIMEOUT
    pending = list(data_objects)
    while pending:
        for data in pending:
            data.update()
            if data.status == "ER":
                raise RuntimeError(
                    f"Data {data.id} ({data.process.slug}) failed: {data.process_error}"
                )
        pending = [data for data in pending if data.status != "OK"]
        if pending and time.monotonic() > deadline:
            ids = ", ".join(str(data.id) for data in pending)
            raise TimeoutError(f"Data {ids} not done after {TIMEOUT} s.")
        if pending:
            time.sleep(5)


def create_collection(res: Resolwe, slug: str) -> Collection:
    """Create an empty collection ``slug``, removing an earlier one."""
    for collection in res.collection.filter(slug=slug):
        collection.delete(force=True)
    return res.collection.create(name=slug, slug=slug)


def move_to_sample(data: Data, sample: Sample):
    """Move ``data`` to ``sample`` and delete the sample it was created in."""
    created_in = data.sample
    if created_in is not None and created_in.id == sample.id:
        return
    data.sample = sample
    data.save()
    if created_in is not None:
        created_in.delete(force=True)


def name_sample(data: Data, name: str) -> Sample:
    """Name the sample of an uploaded data object; return the sample.

    Sample slugs are unique across the server, so the tests find samples by
    name within their collection.
    """
    sample = data.sample
    sample.name = name
    sample.save()
    return sample


def seed_tables(res: Resolwe):
    """Seed reads, expressions and MultiQC reports of RNATables and QCTables."""
    collection = create_collection(res, TABLES_COLLECTION)

    reads = {
        name: res.run(
            slug="upload-fastq-single",
            input={"src": os.path.join(FILES, "reads.fastq.gz")},
            collection=collection,
            data_name=f"{name}_reads",
        )
        for name in SAMPLES
    }
    expressions = {
        name: res.run(
            slug="upload-expression",
            input={
                "rc": os.path.join(SEED_FILES, f"{name}_rc.tab.gz"),
                "exp": os.path.join(SEED_FILES, f"{name}_exp.tab.gz"),
                "exp_name": "TPM",
                "exp_type": "TPM",
                "source": "ENSEMBL",
                "species": SPECIES,
                "build": BUILD,
            },
            collection=collection,
            data_name=f"{name}_expression",
        )
        for name in SAMPLES
    }
    wait_until_done([*reads.values(), *expressions.values()])

    reports = {}
    for name in SAMPLES:
        sample = name_sample(reads[name], name)
        move_to_sample(expressions[name], sample)
        reports[name] = res.run(
            slug="multiqc",
            input={"data": [reads[name].id]},
            collection=collection,
            data_name=f"{name}_multiqc",
        )
    wait_until_done(list(reports.values()))
    for name in SAMPLES:
        move_to_sample(reports[name], reads[name].sample)

    collection.permissions.set_user(USER_USERNAME, "view")


def seed_variants(res: Resolwe) -> list[dict]:
    """Seed the VCF and BAM files of VariantTables.

    Return the input of ``seed_variants.py``.
    """
    collection = create_collection(res, VARIANTS_COLLECTION)

    uploads = {}
    for name in SAMPLES:
        uploads[name] = (
            res.run(
                slug="upload-variants-vcf",
                input={
                    "src": os.path.join(SEED_FILES, "variants.vcf.gz"),
                    "species": SPECIES,
                    "build": BUILD,
                },
                collection=collection,
                data_name=f"{name}_variants",
            ),
            res.run(
                slug="upload-bam",
                input={
                    "src": os.path.join(SEED_FILES, "alignment.bam"),
                    "species": SPECIES,
                    "build": BUILD,
                },
                collection=collection,
                data_name=f"{name}_alignment",
            ),
        )
    wait_until_done([data for pair in uploads.values() for data in pair])

    # upload-variants-vcf creates no sample, upload-bam does.
    for name, (variants, alignment) in uploads.items():
        move_to_sample(variants, name_sample(alignment, name))

    collection.permissions.set_user(USER_USERNAME, "view")

    return [
        {"variants": variants.id, "bam": alignment.id}
        for variants, alignment in uploads.values()
    ]


def main():
    """Seed both collections and write the input of ``seed_variants.py``."""
    (variants_json,) = sys.argv[1:]
    res = Resolwe(ADMIN_EMAIL, ADMIN_PASSWORD, URL)
    seed_tables(res)
    pairs = seed_variants(res)
    with open(variants_json, "w") as handle:
        json.dump(
            {
                "pairs": pairs,
                "mutations": MUTATIONS,
                "species": SPECIES,
                "build": BUILD,
            },
            handle,
        )


if __name__ == "__main__":
    main()
