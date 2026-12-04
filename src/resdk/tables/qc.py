""".. Ignore pydocstyle D400.

========
QCTables
========

.. autoclass:: QCTables
    :members:
    :inherited-members:

    .. automethod:: __init__

"""

import re
import warnings
from collections import Counter, defaultdict
from contextlib import suppress
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd
from packaging.version import Version

from resdk.resources import Collection, Data

from .base import BaseTables
from .qc_mappings import (
    BOWTIE2_MAP,
    GENEBODY_BIAS_MAP,
    GENERAL_ALIGNMENT_MAP,
    GENERAL_FASTQ_MAP,
    GENERAL_QC_MAP,
    GENERAL_QUANTIFICATION_MAP,
    MACS_POSTPEAK_MAP,
    MACS_PREPEAK_MAP,
    MACS_SUMMARY_MAP,
    MITOCHONDRIAL_CONTENT_MAP,
    PICARD_ALIGNMENT_MAP,
    PICARD_DUPS_MAP,
    PICARD_INSERT_SIZE_MAP,
    PICARD_METHYLATION_MAP,
    PICARD_WGS_MAP,
    QORTS_SUMMARY_MAP,
    SAMPLE_INFO_MAP,
)

# MultiQC removes these suffixes from sample names in the generated tables and .txt files.
# The list of suffixes to remove is defined in the
# ``resolwe_docker_images/common/assets/multiqc_config.yml`` file within the
# https://github.com/genialis/resolwe-docker-images repository.
MQC_CLEANED_SFXS = [
    ".gz",
    ".fastq",
    ".fq",
    ".bam",
    ".sam",
    ".sra",
    "_tophat",
    "_star_aligned",
    "_fastqc",
    "_preprocessed",
    "_downsampled",
    ".rRNA",
    "fastqgz",
]

# Lowercase names of the mitochondrial contig in common genome assemblies:
# ``MT`` (Ensembl vertebrates), ``chrM`` (UCSC and GENCODE), ``Mito`` (Ensembl
# Saccharomyces cerevisiae). Contig names are compared case-insensitively.
MITOCHONDRIAL_CONTIGS = {"mt", "chrm", "chrmt", "m", "mito"}


def _filter_and_rename_columns(df, column_map):
    """Filter, apply a scaling factor and rename columns based on provided specifications."""
    result = pd.DataFrame(index=df.index)

    for col in column_map:
        names = col.get("name", [])
        slug = col.get("slug", "")
        scaling_factor = col.get("scaling_factor", {})

        if isinstance(names, str):
            names = [names]

        for name in names:
            if name in df.columns:
                # Some column values are given a specific format (e.g. millions)
                # and need to be scaled on a common scale
                result[slug] = df[name] * scaling_factor.get(name, 1)
                break

    return result


def _aggregate_df(df, column_map, prefix=None):
    """Perform aggregation on specified columns of a DataFrame and return a Series."""
    agg_map = {
        col["slug"]: (
            # This fixes an issue where pandas mistakenly interprets "first" as a method
            (lambda x: x.iloc[0]) if col["agg_func"] == "first" else col["agg_func"]
        )
        for col in column_map
        if col["slug"] in df.columns
    }
    series = df.agg(agg_map)

    if prefix:
        series = series.add_prefix(prefix)

    return series


def _clean_sample_name(
    filename: str,
) -> str:
    """Clean sample name extensions to match MultiQC output."""
    sfx_pattern = re.compile(
        r"(" + "|".join(map(re.escape, MQC_CLEANED_SFXS)) + r").*$"
    )
    return sfx_pattern.sub("", filename)


def _file_name(entry) -> str:
    """Return the file name from a single Resolwe file field entry."""
    if isinstance(entry, dict):
        return entry.get("file", "")
    return str(entry)


def _mate_file_groups(reads_output: dict) -> Optional[list[list[str]]]:
    """Group cleaned FASTQ file names by read mate from a reads object's output.

    The reads object merges the per-lane input files into a single FASTQ file
    per mate, exposed on its output regardless of the process that produced it:
    ``fastq`` (and ``fastq2`` for paired-end libraries). The returned value
    contains one list of cleaned MultiQC sample names per read mate: two lists
    for paired-end libraries and a single list for single-end libraries.

    Returns ``None`` if the output does not describe FASTQ files.
    """
    if "fastq" in reads_output and "fastq2" in reads_output:
        mate_keys = ["fastq", "fastq2"]
    elif "fastq" in reads_output:
        mate_keys = ["fastq"]
    else:
        return None

    return [
        [
            _clean_sample_name(Path(_file_name(entry)).name)
            for entry in (reads_output.get(key) or [])
        ]
        for key in mate_keys
    ]


def _sum_mate_read_counts(df, fragment_columns, fastq_names_per_mate, name):
    """Sum the per-lane read counts within each read mate onto a single row.

    The fragment-count columns hold the FastQC total sequences per FASTQ file.
    For each read mate (R1/R2), the matching MultiQC rows are summed across
    sequencing lanes and the total is written to a single row. The downstream
    mean aggregation (see ``_aggregate_df`` and the ``mean`` agg_func in
    ``qc_mappings``) then yields the sequenced fragment count: read pairs for
    paired-end libraries or reads for single-end libraries.
    """
    df = df.copy()

    if fastq_names_per_mate is None:
        warnings.warn(
            "Could not resolve the FASTQ file names from the reads object "
            "that was used as MultiQC input for "
            f"sample {name}; fragment counts are left empty.",
            UserWarning,
        )
        df.loc[:, fragment_columns] = pd.NA
        return df

    # MultiQC renders FastQC row labels in general stats table as "<sample_name> | <fastq_name>";
    # the part after the "|" can be matched to reads object file name outputs. Only labels with
    # exactly one "|" carry a FASTQ name; any other label does not and is ignored.
    mqc_fastqc_row_labels = df.index.map(
        lambda x: str(x).split("|")[1].strip() if str(x).count("|") == 1 else pd.NA
    )
    for fragment_col in fragment_columns:
        per_mate_sums = {}

        for mate_fastq_names in fastq_names_per_mate:
            matching_rows = (
                mqc_fastqc_row_labels.isin(mate_fastq_names) & df[fragment_col].notna()
            )

            if not matching_rows.any():
                continue

            # The first MultiQC row label is used as the index
            placeholder_index = df.index[matching_rows][0]

            # Sum across lanes values per mate
            per_mate_sums[placeholder_index] = df.loc[matching_rows, fragment_col].sum()

        # Wipe original values (total read counts - see qc_mappings)
        df[fragment_col] = pd.NA

        for placeholder_index, per_mate_sum in per_mate_sums.items():
            df.loc[placeholder_index, fragment_col] = per_mate_sum

    return df


def general_multiqc_parser(file_object, name, column_map, fastq_names_per_mate=None):
    """General parser for MultiQC files.

    If the column_map argument is not specified the function will retain the original column names
    and apply mean aggregation to the rows.
    """

    df = pd.read_csv(file_object, sep="\t", index_col=0).convert_dtypes()

    if column_map:
        df = _filter_and_rename_columns(df=df, column_map=column_map)
    else:
        # Mean aggregation was chosen as a default aggregation function
        # for columns that are not specified in the column_map.
        column_map = [{"slug": col, "agg_func": "mean"} for col in df.columns]

    if df.empty:
        return pd.Series(name=name)

    # These columns are specified to be mapped from actual read counts.
    # The values are replaced with per mate sums in _sum_mate_read_counts.
    fragment_metrics = [
        "estimated_fragment_count_raw",
        "estimated_fragment_count_trimmed",
    ]
    fragment_columns = [col for col in fragment_metrics if col in df.columns]

    if fragment_columns:
        df = _sum_mate_read_counts(df, fragment_columns, fastq_names_per_mate, name)

    series = _aggregate_df(df=df, column_map=column_map)

    series.name = name

    return series


def macs_prepeak_parser(file_object, name, column_map, sample_name):
    """MAC2 prepeak parser for MultiQC files.

    This function separates the case and control samples and then performs aggregation.
    The output is a series where case and control samples are denoted with a prefix in the column names.
    """
    df = pd.read_csv(file_object, sep="\t", index_col=0)

    if df.empty:
        return pd.Series(name=name)

    df = _filter_and_rename_columns(df=df, column_map=column_map)

    # Convert columns with percentage (%) symbols to float. The decision rests
    # on the present values: strings are ``object`` columns on pandas 2 and
    # ``str`` columns on pandas 3, and on pandas 3 ``.str.endswith`` reports
    # False for a missing cell, so an ``all()`` over the column would skip it.
    for column in df.columns:
        values = df[column].dropna()
        if len(values) and all(isinstance(v, str) and v.endswith("%") for v in values):
            df[column] = df[column].str.rstrip("%").astype(float) / 100

    case_df = df[df.index == sample_name]
    control_df = df[df.index == f"Background of {sample_name}"]

    case_series = _aggregate_df(
        df=case_df,
        column_map=column_map,
        prefix="case_",
    )

    control_series = _aggregate_df(
        df=control_df,
        column_map=column_map,
        prefix="control_",
    )

    series = pd.concat([case_series, control_series])
    series.name = name
    return series


def samtools_idxstats_parser(file_object, name, **kwargs):
    """Parse samtools idxstats file.

    The columns correspond to contigs in the input annotation file.
    The individual values have the following format:
        [# mapped read-segments, contig length (bp)]

    This parser creates a MultiIndex DataFrame with columns
    reflecting the contig and its mapped read segments and contig length.
    """

    def _extract_numbers(s):
        s = s.strip("[]")
        mapped, unmapped = s.split(",")
        return int(mapped.strip()), int(unmapped.strip())

    df = pd.read_csv(file_object, sep="\t", index_col=0)

    if df.empty:
        return pd.Series(name=name)

    level1_columns = ["mapped_segments", "contig_length"]
    columns = pd.MultiIndex.from_product(
        [
            df.columns,
            level1_columns,
        ],
    )

    df_multi = pd.DataFrame(columns=columns, index=df.index)

    for col in df.columns:
        df_multi[(col, level1_columns[0])], df_multi[(col, level1_columns[1])] = zip(
            *df[col].apply(_extract_numbers)
        )

    series = df_multi.squeeze()
    series.name = name
    return series


def mitochondrial_content_parser(file_object, name, **kwargs):
    """Compute the mitochondrial content from a samtools idxstats file.

    MultiQC writes the file with one row per sample and one column per contig,
    and each cell holds ``[mapped read segments, contig length]``. The content
    is the percentage of mapped read segments that samtools idxstats counts on
    the mitochondrial contig (see ``MITOCHONDRIAL_CONTIGS``) out of the mapped
    read segments on all contigs. It is missing if the alignment has no
    mitochondrial contig or no mapped read segments.

    samtools idxstats counts alignment records: a read that maps to several
    loci is counted once per alignment, and the two mates of a read pair are
    counted separately. The content is therefore not exactly the percentage of
    mapped reads.

    :raises ValueError: if the file does not hold exactly one sample or a cell
        is not in the above format
    """
    df = pd.read_csv(file_object, sep="\t", index_col=0, dtype=str)
    if len(df) != 1:
        raise ValueError(f"Expected one sample in the file, found {len(df)}.")

    mapped = df.iloc[0].str.extract(r"^\[\s*(\d+)\s*,\s*\d+\s*\]$", expand=False)
    if mapped.isna().any():
        raise ValueError("Expected each cell to be [mapped segments, length].")

    mapped = mapped.astype(int)
    is_mitochondrial = mapped.index.str.lower().isin(MITOCHONDRIAL_CONTIGS)
    total = mapped.sum()

    if is_mitochondrial.any() and total > 0:
        percent = 100 * mapped[is_mitochondrial].sum() / total
    else:
        percent = pd.NA

    return pd.Series({"mitochondrial_reads_percent": percent}, name=name)


def qorts_genebody_parser(file_object, name, **kwargs):
    """Parse QoRTs genebody coverage file."""

    df = pd.read_csv(file_object, sep="\t", index_col=0)

    if df.empty:
        return pd.Series(name=name)

    df.columns = df.columns.astype(float).round(1)
    df_sorted = df[sorted(df.columns, key=float)]

    series = df_sorted.squeeze()
    series.name = name
    return series


def genebody_coverage_bias(profile: pd.Series):
    """Return the 5' to 3' bias of a gene body coverage profile.

    The bias is the share of coverage in the 3' half of the gene body minus
    the share in the 5' half. It ranges from -1 to 1: 0 means balanced
    coverage, positive values mean more coverage toward the 3' end and
    negative values more toward the 5' end.

    The value is missing if the profile is empty, has missing, negative or
    infinite values or has no coverage.

    :param profile: coverage of each gene body bin, indexed by the upper bound
                    of the bin in percent of the gene body length (5' -> 3')
    """
    if (
        profile.empty
        or profile.isna().any()
        or np.isinf(profile).any()
        or (profile < 0).any()
    ):
        return pd.NA
    total = profile.sum()
    if not total > 0:
        return pd.NA
    share = profile / total
    return share[share.index > 50].sum() - share[share.index <= 50].sum()


def qorts_genebody_bias_parser(file_object, name, **kwargs):
    """Parse QoRTs genebody coverage file into its 5' to 3' bias.

    The bias is missing if the file does not hold exactly one profile, see
    :func:`genebody_coverage_bias`. It is also missing, with a warning, if the
    file cannot be parsed, so that one malformed file does not fail the table
    of the whole collection.
    """
    bias = pd.NA
    try:
        profile = qorts_genebody_parser(file_object, name)
        if isinstance(profile, pd.Series):
            bias = genebody_coverage_bias(profile)
    # An empty file raises EmptyDataError (a ValueError) and a non-numeric bin
    # label a ValueError. A non-numeric value raises a TypeError, and a file
    # with a single bin an AttributeError, as its profile is not a Series.
    except (ValueError, TypeError, AttributeError) as error:
        warnings.warn(
            f"Could not parse the gene body coverage of sample {name}; "
            f"its gene body coverage bias is left empty: {error}",
            UserWarning,
        )
    return pd.Series({"genebody_coverage_bias": bias}, name=name)


class QCTables(BaseTables):
    """A helper class to fetch collection's QC data.

    QC data is read from the collection's MultiQC reports. Each QC table
    is an attribute named after a data type or a group of data types.
    A data type attribute returns one table with samples in rows. A group
    attribute returns the tables of all data types in the group, combined
    column-wise into one table.

    A simple example:

    .. code-block:: python

        # Get Collection object
        collection = res.collection.get("collection-slug")

        # Fetch collection qc (RNA-seq metrics) and metadata
        tables = QCTables(collection)
        tables.rnaseq
        tables.meta
    """

    process_type = "data:multiqc:"

    # Fetch the MultiQC input in addition to the base fields so the origin
    # reads object (and its read-mate layout) can be resolved for fragment
    # count reporting. The process version tells which data types a report
    # can be used for (see ``min_process_version`` in ``DATA_TYPES``).
    DATA_FIELDS = BaseTables.DATA_FIELDS + ["input", "process__version"]

    # Data types:
    # The properties are invoked dynamically based on the data type name.
    # e.g. QCTables(collection).sample_info
    SAMPLE_INFO = "sample_info"
    GENERAL_FASTQ = "general_fastq"
    GENERAL_ALIGNMENT = "general_alignment"
    GENERAL_QUANTIFICATION = "general_quantification"
    GENERAL_QC = "general_qc"
    MACS_SUMMARY = "macs_summary"
    MACS_PREPEAK = "macs_prepeak_metrics"
    MACS_POSTPEAK = "macs_postpeak_metrics"
    PICARD_WGS_METRICS = "picard_wgs_metrics"
    PICARD_ALIGNMENT_SUMMARY = "picard_alignment_summary"
    PICARD_DUPLICATION_METRICS = "picard_duplication_metrics"
    PICARD_INSERT_SIZE_METRICS = "picard_insert_size_metrics"
    PICARD_METHYLATION_METRICS = "picard_methylation_metrics"
    SAMTOOLS_IDXSTATS = "samtools_idxstats"
    MITOCHONDRIAL_CONTENT = "mitochondrial_content"
    SAMTOOLS_FLAGSTAT = "samtools_flagstat"
    QORTS_SUMMARY = "qorts_summary"
    QORTS_GENEBODY = "qorts_genebody"
    GENEBODY_BIAS = "genebody_bias"
    BOWTIE2_SUMMARY = "bowtie2_summary"

    # Data groups:
    # Groups were created based on the data types included in the MultiQC report generated by the
    # corresponding Resolwe pipelines.
    # Some data types are not assigned to any groups, even though they are part of the MultiQC report
    # generated by the Resolwe pipelines. This is a design choice to keep the less relevant data
    # from cluttering the output tables.
    RNASEQ_GROUP = "rnaseq"
    WGS_GROUP = "wgs"
    CHIPSEQ_GROUP = "chipseq"
    WGBS_GROUP = "wgbs"
    CUTNRUN_GROUP = "cutnrun"
    ATACSEQ_GROUP = "atacseq"
    WES_GROUP = "wes"

    # Not all data types have column mappings, some retain the original column names.
    # This is especially important for data types where column names may vary between samples,
    # e.g. samtools idxstats column names are based on contig names in the alignment index file.
    # A data type with "best_effort" set leaves the values of a sample empty, with a warning,
    # when its file is missing from the report or cannot be parsed.
    DATA_TYPES = {
        SAMPLE_INFO: {
            "file": "multiqc_data/multiqc_sample_info.txt",
            "parser": general_multiqc_parser,
            "column_map": SAMPLE_INFO_MAP,
            "groups": [
                CHIPSEQ_GROUP,
                WGS_GROUP,
                RNASEQ_GROUP,
                WGBS_GROUP,
                CUTNRUN_GROUP,
                ATACSEQ_GROUP,
                WES_GROUP,
            ],
        },
        GENERAL_FASTQ: {
            "file": "multiqc_data/multiqc_general_stats.txt",
            "parser": general_multiqc_parser,
            "column_map": GENERAL_FASTQ_MAP,
            "groups": [
                CHIPSEQ_GROUP,
                WGS_GROUP,
                RNASEQ_GROUP,
                WGBS_GROUP,
                CUTNRUN_GROUP,
                ATACSEQ_GROUP,
                WES_GROUP,
            ],
        },
        GENERAL_ALIGNMENT: {
            "file": "multiqc_data/multiqc_general_stats.txt",
            "parser": general_multiqc_parser,
            "column_map": GENERAL_ALIGNMENT_MAP,
            # Currently includes only STAR alignment metrics
            # STAR is used only in the RNA-seq pipeline
            "groups": [
                RNASEQ_GROUP,
            ],
        },
        GENERAL_QUANTIFICATION: {
            "file": "multiqc_data/multiqc_general_stats.txt",
            "parser": general_multiqc_parser,
            "column_map": GENERAL_QUANTIFICATION_MAP,
            "groups": [RNASEQ_GROUP],
        },
        GENERAL_QC: {
            "file": "multiqc_data/multiqc_general_stats.txt",
            "parser": general_multiqc_parser,
            "column_map": GENERAL_QC_MAP,
            # Currently includes only RNA-seq QC metrics
            # from QoRTs and RNA-SeQC
            "groups": [RNASEQ_GROUP],
        },
        MACS_SUMMARY: {
            "file": "multiqc_data/multiqc_macs.txt",
            "parser": general_multiqc_parser,
            "column_map": MACS_SUMMARY_MAP,
            "groups": [CHIPSEQ_GROUP, CUTNRUN_GROUP, ATACSEQ_GROUP],
        },
        MACS_PREPEAK: {
            "file": "multiqc_data/multiqc_chip_seq_prepeak_qc.txt",
            "parser": macs_prepeak_parser,
            "column_map": MACS_PREPEAK_MAP,
            "groups": [CHIPSEQ_GROUP, CUTNRUN_GROUP, ATACSEQ_GROUP],
        },
        MACS_POSTPEAK: {
            "file": "multiqc_data/multiqc_chip_seq_postpeak_qc.txt",
            "parser": general_multiqc_parser,
            "column_map": MACS_POSTPEAK_MAP,
            "groups": [CHIPSEQ_GROUP, CUTNRUN_GROUP, ATACSEQ_GROUP],
        },
        PICARD_WGS_METRICS: {
            "file": "multiqc_data/multiqc_picard_wgsmetrics.txt",
            "parser": general_multiqc_parser,
            "column_map": PICARD_WGS_MAP,
            "groups": [WGS_GROUP, WGBS_GROUP],
        },
        PICARD_ALIGNMENT_SUMMARY: {
            "file": "multiqc_data/multiqc_picard_AlignmentSummaryMetrics.txt",
            "parser": general_multiqc_parser,
            "column_map": PICARD_ALIGNMENT_MAP,
            "groups": [WGS_GROUP, WGBS_GROUP],
        },
        PICARD_DUPLICATION_METRICS: {
            "file": "multiqc_data/multiqc_picard_dups.txt",
            "parser": general_multiqc_parser,
            "column_map": PICARD_DUPS_MAP,
            "groups": [WGS_GROUP, WGBS_GROUP, CUTNRUN_GROUP, WES_GROUP],
        },
        PICARD_INSERT_SIZE_METRICS: {
            "file": "multiqc_data/multiqc_picard_insertSize.txt",
            "parser": general_multiqc_parser,
            "column_map": PICARD_INSERT_SIZE_MAP,
            "groups": [WGS_GROUP, WGBS_GROUP],
        },
        PICARD_METHYLATION_METRICS: {
            "file": "multiqc_data/multiqc_picard_RrbsSummaryMetrics.txt",
            "parser": general_multiqc_parser,
            "column_map": PICARD_METHYLATION_MAP,
            "groups": [WGBS_GROUP],
        },
        SAMTOOLS_IDXSTATS: {
            "file": "multiqc_data/multiqc_samtools_idxstats.txt",
            "parser": samtools_idxstats_parser,
            "column_map": [],
            "groups": [],
        },
        MITOCHONDRIAL_CONTENT: {
            "file": "multiqc_data/multiqc_samtools_idxstats.txt",
            "parser": mitochondrial_content_parser,
            "column_map": MITOCHONDRIAL_CONTENT_MAP,
            "groups": [RNASEQ_GROUP],
            # Older MultiQC reports may lack the file or hold it in another
            # format. Such samples get empty values instead of failing the
            # rnaseq group, which did not need the file before.
            "best_effort": True,
        },
        SAMTOOLS_FLAGSTAT: {
            "file": "multiqc_data/multiqc_samtools_flagstat.txt",
            "parser": general_multiqc_parser,
            "column_map": [],
            "groups": [],
        },
        QORTS_SUMMARY: {
            "file": "multiqc_data/multiqc_qorts.txt",
            "parser": general_multiqc_parser,
            "column_map": QORTS_SUMMARY_MAP,
            "groups": [],
        },
        # Optional data types have a file that only some MultiQC reports
        # include. Samples without the file get missing values. The gene body
        # coverage file is made only by RNA-seq workflows that run QoRTs,
        # starting with MultiQC process version 1.23.0.
        QORTS_GENEBODY: {
            "file": "multiqc_data/multiqc_genebody_qc.txt",
            "parser": qorts_genebody_parser,
            "column_map": [],
            "groups": [],
            "optional": True,
        },
        GENEBODY_BIAS: {
            "file": "multiqc_data/multiqc_genebody_qc.txt",
            "parser": qorts_genebody_bias_parser,
            "column_map": GENEBODY_BIAS_MAP,
            "groups": [RNASEQ_GROUP],
            "optional": True,
            # Samples whose report was made by an older MultiQC process version
            # get missing values. Versions up to 1.25.0 profile all genes
            # instead of the genes in the upper-middle quartile of expression,
            # and 1.26.0 can do either, so their bias is not comparable.
            "min_process_version": "1.27.0",
        },
        BOWTIE2_SUMMARY: {
            "file": "multiqc_data/multiqc_bowtie2.txt",
            "parser": general_multiqc_parser,
            "column_map": BOWTIE2_MAP,
            "groups": [CUTNRUN_GROUP, ATACSEQ_GROUP],
        },
    }

    # The data type and group tables are served by ``__getattr__`` and declared
    # here for type checkers and the docs. Do not assign them a value: a class
    # attribute would be found first and ``__getattr__`` would not be called.
    sample_info: pd.DataFrame
    """Sample information from the MultiQC report, one row per sample."""
    general_fastq: pd.DataFrame
    """FASTQ metrics from MultiQC general statistics, one row per sample."""
    general_alignment: pd.DataFrame
    """STAR alignment metrics from MultiQC general statistics, one row per sample."""
    general_quantification: pd.DataFrame
    """Quantification metrics from MultiQC general statistics, one row per sample."""
    general_qc: pd.DataFrame
    """QoRTs and RNA-SeQC metrics from MultiQC general statistics, one row per sample."""
    macs_summary: pd.DataFrame
    """MACS2 summary from the MultiQC report, one row per sample."""
    macs_prepeak_metrics: pd.DataFrame
    """ChIP-seq prepeak QC metrics from the MultiQC report, one row per sample."""
    macs_postpeak_metrics: pd.DataFrame
    """ChIP-seq postpeak QC metrics from the MultiQC report, one row per sample."""
    picard_wgs_metrics: pd.DataFrame
    """Picard WGS metrics from the MultiQC report, one row per sample."""
    picard_alignment_summary: pd.DataFrame
    """Picard alignment summary metrics from the MultiQC report, one row per sample."""
    picard_duplication_metrics: pd.DataFrame
    """Picard duplication metrics from the MultiQC report, one row per sample."""
    picard_insert_size_metrics: pd.DataFrame
    """Picard insert size metrics from the MultiQC report, one row per sample."""
    picard_methylation_metrics: pd.DataFrame
    """Picard RRBS summary metrics from the MultiQC report, one row per sample."""
    samtools_idxstats: pd.DataFrame
    """Samtools idxstats from the MultiQC report, one row per sample."""
    mitochondrial_content: pd.DataFrame
    """Percentage of mapped read segments on the mitochondrial contig, one row per sample."""
    samtools_flagstat: pd.DataFrame
    """Samtools flagstat from the MultiQC report, one row per sample."""
    qorts_summary: pd.DataFrame
    """QoRTs summary from the MultiQC report, one row per sample."""
    qorts_genebody: pd.DataFrame
    """QoRTs gene body coverage from the MultiQC report, one row per sample."""
    genebody_bias: pd.DataFrame
    """5' to 3' bias of the QoRTs gene body coverage, one row per sample."""
    bowtie2_summary: pd.DataFrame
    """Bowtie2 summary from the MultiQC report, one row per sample."""

    rnaseq: pd.DataFrame
    """RNA-seq data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq``, ``general_alignment``,
    ``general_quantification``, ``general_qc``, ``mitochondrial_content`` and
    ``genebody_bias``.
    """
    wgs: pd.DataFrame
    """WGS data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq``, ``picard_wgs_metrics``,
    ``picard_alignment_summary``, ``picard_duplication_metrics`` and
    ``picard_insert_size_metrics``.
    """
    chipseq: pd.DataFrame
    """ChIP-seq data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq``, ``macs_summary``,
    ``macs_prepeak_metrics`` and ``macs_postpeak_metrics``.
    """
    wgbs: pd.DataFrame
    """WGBS data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq``, ``picard_wgs_metrics``,
    ``picard_alignment_summary``, ``picard_duplication_metrics``,
    ``picard_insert_size_metrics`` and ``picard_methylation_metrics``.
    """
    cutnrun: pd.DataFrame
    """CUT&RUN data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq``, ``macs_summary``,
    ``macs_prepeak_metrics``, ``macs_postpeak_metrics``,
    ``picard_duplication_metrics`` and ``bowtie2_summary``.
    """
    atacseq: pd.DataFrame
    """ATAC-seq data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq``, ``macs_summary``,
    ``macs_prepeak_metrics``, ``macs_postpeak_metrics`` and ``bowtie2_summary``.
    """
    wes: pd.DataFrame
    """WES data types joined into one table, one row per sample.

    Data types: ``sample_info``, ``general_fastq`` and
    ``picard_duplication_metrics``.
    """

    def __init__(
        self,
        collection: Collection,
        cache_dir: Optional[str] = None,
        progress_callable: Optional[Callable] = None,
        **kwargs,
    ):
        """Initialize class.

        :param collection: collection to use
        :param cache_dir: cache directory location, if not specified system specific
                          cache directory is used
        :param progress_callable: custom callable that can be used to report
                                  progress. By default, progress is written to
                                  stderr with tqdm
        """
        super().__init__(collection, cache_dir, progress_callable, **kwargs)
        self.data_groups = list(
            set(group for data in self.DATA_TYPES.values() for group in data["groups"])
        )

        # Some MultiQC files back more than one data type. For example
        # multiqc_general_stats.txt is the source of general_fastq,
        # general_alignment, general_quantification and general_qc, which are
        # just different column subsets of it. Such a file is worth keeping in
        # memory so that it is downloaded once per sample instead of once per
        # sample and data type.
        file_counts = Counter(data["file"] for data in self.DATA_TYPES.values())
        self._shared_files = {file for file, count in file_counts.items() if count > 1}
        # Shared report file name -> {sample id: raw file content}.
        self._raw_reports = defaultdict(dict)

    @lru_cache()
    def _mate_fastq_groups(self) -> dict[int, Optional[list[list[str]]]]:
        """Map each sample id to its read-mate FASTQ file grouping.

        The grouping is derived from the reads (FASTQ) object used as input to
        the sample's MultiQC data object. For each sample the oldest such reads
        object is used, i.e. the uploaded reads rather than a downstream (e.g.
        trimmed) object.

        The reads objects for all samples are resolved up front, in batched
        queries, so that no per-sample API request is issued from within the async
        download coroutines. Each value is one list of cleaned MultiQC sample
        names per read mate (see :func:`_mate_file_groups`), or ``None`` if the
        origin reads object cannot be resolved.
        """
        sample_to_input_ids = {}
        all_input_ids = set()
        for data_obj in self._data:
            input_ids = data_obj.input.get("data") or []
            if input_ids:
                sample_to_input_ids[data_obj.sample.id] = input_ids
                all_input_ids.update(input_ids)

        if not all_input_ids:
            return {}

        # Query in batches: a single query with all ids exceeds the URL length
        # limit on large collections. A batch matches at most batch_size
        # objects, so each one is fetched in a single request.
        all_input_ids = sorted(all_input_ids)
        batch_size = 500
        reads_output = {}
        for i in range(0, len(all_input_ids), batch_size):
            reads_output.update(
                (reads.id, reads.output)
                for reads in self.resolwe.data.filter(
                    id__in=all_input_ids[i : i + batch_size],
                    type="data:reads:fastq:",
                    fields=["id", "output"],
                )
            )

        mate_groups = {}
        for sample_id, input_ids in sample_to_input_ids.items():
            # Use the oldest reads object, i.e. the one with the smallest id.
            candidate_ids = sorted(id_ for id_ in input_ids if id_ in reads_output)
            mate_groups[sample_id] = (
                _mate_file_groups(reads_output[candidate_ids[0]])
                if candidate_ids
                else None
            )

        return mate_groups

    async def _download_data(self, data_type: str) -> pd.DataFrame:
        """Download data, resolving the FASTQ mate-group map up front.

        Resolving the reads objects requires a blocking API request. Doing it
        before delegating to the async download keeps it out of the per-file
        coroutines, where it would block the asyncio event loop and serialize
        the otherwise parallel downloads.

        When the file backing ``data_type`` was already downloaded for another
        data type, it is parsed from memory and no request is made at all.

        The table of an optional data type has a row for every sample, and
        all of its mapped columns, even if only some or none of the samples
        have the file.

        Samples whose report was made by a process version older than the
        ``min_process_version`` of the data type get missing values. Their
        file is still downloaded, as other data types may share it.
        """
        if data_type == self.GENERAL_FASTQ:
            self._mate_fastq_groups()

        report_file = self.DATA_TYPES[data_type]["file"]
        if raw_reports := self._raw_reports.get(report_file):
            df = self._parse_raw_reports(data_type, raw_reports)
        else:
            try:
                df = await super()._download_data(data_type)
            except BaseException:
                # Keep only content of files that were downloaded in full, so
                # that a failed download leaves nothing behind, just as it does
                # for the tables themselves.
                self._raw_reports.pop(report_file, None)
                raise

        if self.DATA_TYPES[data_type].get("best_effort"):
            df = self._fill_left_out_samples(df, data_type)
        if self.DATA_TYPES[data_type].get("optional"):
            df = self._reindex_optional(df, data_type)
        if min_version := self.DATA_TYPES[data_type].get("min_process_version"):
            df = self._clear_older_versions(df, min_version)
        return df

    def _clear_older_versions(self, df: pd.DataFrame, min_version: str) -> pd.DataFrame:
        """Set the values of samples processed before ``min_version`` to missing.

        The version is that of the process that made the MultiQC report of the
        sample.
        """
        older_ids = [
            data_obj.sample.id
            for data_obj in self._data
            if Version(data_obj.process.version) < Version(min_version)
        ]
        df.loc[df.index.intersection(older_ids)] = pd.NA
        return df

    def _fill_left_out_samples(self, df: pd.DataFrame, data_type: str) -> pd.DataFrame:
        """Give empty values to the samples left out of a best-effort table.

        A sample is left out if its report has no file for ``data_type`` or the
        file cannot be parsed. Warn once about all such samples. Every column
        of the column map is kept, even if no sample has a value in it.
        """
        sample_ids = sorted(d.sample.id for d in self._data)
        left_out = sorted(set(sample_ids) - set(df.index))
        if left_out:
            warnings.warn(
                f"The {self.DATA_TYPES[data_type]['file']} file is missing from "
                "the MultiQC report or cannot be parsed for samples "
                f"{left_out}; their {data_type} values are left empty.",
                UserWarning,
            )

        columns = [
            column["slug"] for column in self.DATA_TYPES[data_type]["column_map"]
        ]
        return df.reindex(index=pd.Index(sample_ids, name="sample_id"), columns=columns)

    def _reindex_optional(self, df: pd.DataFrame, data_type: str) -> pd.DataFrame:
        """Add missing rows for samples without the file of ``data_type``.

        The mapped columns are added as well, so that they are present even
        when no sample has the file.
        """
        sample_ids = sorted(data_obj.sample.id for data_obj in self._data)
        df = df.reindex(sample_ids)
        df.index.name = "sample_id"
        for column in self.DATA_TYPES[data_type]["column_map"]:
            if column["slug"] not in df.columns:
                df[column["slug"]] = pd.NA
        return df

    async def _download_file(self, url, session, sample_id, data_type):
        """Download a single report file and parse it.

        ``BaseTables._download_file`` discards the file content as soon as it
        is parsed. For files that back several data types the content is kept
        instead, so that the remaining data types can be built without
        downloading the very same bytes again.
        """
        report_file = self.DATA_TYPES[data_type]["file"]
        if report_file not in self._shared_files:
            return await super()._download_file(url, session, sample_id, data_type)

        content = await self._fetch(session, url)
        self._raw_reports[report_file][sample_id] = content
        with BytesIO(content) as f:
            return self._parse_file(f, sample_id, data_type)

    def _parse_raw_reports(
        self, data_type: str, raw_reports: dict[int, bytes]
    ) -> pd.DataFrame:
        """Build the table for ``data_type`` from already downloaded files.

        Same as ``BaseTables._download_data``, but parses the cached file
        content instead of fetching it.
        """
        parsed = []
        for sample_id, content in raw_reports.items():
            with BytesIO(content) as f:
                parsed.append(self._parse_file(f, sample_id, data_type))

        return self._merge_parsed(parsed)

    def _merge_parsed(self, parsed: list) -> pd.DataFrame:
        """Merge per-sample parsed objects, leaving out unparsable files.

        ``_parse_file`` returns ``None`` for a file of a best-effort data type
        that cannot be parsed.
        """
        parsed = [series for series in parsed if series is not None]
        if not parsed:
            return pd.DataFrame(index=pd.Index([], name="sample_id"))
        return super()._merge_parsed(parsed)

    def _parse_file(self, file_obj, sample_id, data_type):
        """Parse file object and return one DataFrame line.

        Return ``None`` if the file of a best-effort data type cannot be parsed.
        """
        if data_type not in self.DATA_TYPES:
            raise ValueError(f"Unknown data type: {data_type}")

        sample = next((s for s in self._samples if s.id == sample_id), None)

        if data_type == self.MACS_PREPEAK:
            return self.DATA_TYPES[data_type]["parser"](
                file_object=file_obj,
                name=sample_id,
                column_map=self.DATA_TYPES[data_type]["column_map"],
                sample_name=_clean_sample_name(sample.name),
            )

        fastq_names_per_mate = None
        if data_type == self.GENERAL_FASTQ:
            fastq_names_per_mate = self._mate_fastq_groups().get(sample_id)

        try:
            return self.DATA_TYPES[data_type]["parser"](
                file_object=file_obj,
                name=sample_id,
                column_map=self.DATA_TYPES[data_type]["column_map"],
                fastq_names_per_mate=fastq_names_per_mate,
            )
        except ValueError:
            if self.DATA_TYPES[data_type].get("best_effort"):
                return None
            raise

    def _get_data_uri(self, data: Data, data_type: str) -> Optional[str]:
        """Get the file path based on data type.

        Return ``None`` if the report has no file for a best-effort or an
        optional data type, so that the sample is skipped instead of failing
        the download.
        """
        if data_type not in self.DATA_TYPES:
            raise ValueError(f"Unknown data type: {data_type}")

        files = data.files(field_name="report_data")
        target_fn = self.DATA_TYPES[data_type]["file"]

        if target_fn not in files:
            # Some MultiQC versions returned the same file with the ``-plot`` suffix
            suffix = Path(target_fn).suffix
            target_fn2 = target_fn.replace(suffix, f"-plot{suffix}")
            if target_fn2 in files:
                return f"{data.id}/{target_fn2}"
            spec = self.DATA_TYPES[data_type]
            if spec.get("best_effort") or spec.get("optional"):
                return None

        return f"{data.id}/{target_fn}"

    @lru_cache()
    def _fetch_group(self, group_name: str) -> pd.DataFrame:
        """Return a DataFrame with QC data for a specific group."""
        data_types = [
            data_type
            for data_type, data in self.DATA_TYPES.items()
            if group_name in data["groups"]
        ]
        data = [self._load_fetch(data_type) for data_type in data_types]
        df = pd.concat(data, axis=1)
        return df

    @lru_cache()
    def _load_fetch(self, data_type):
        df = super()._load_fetch(data_type)
        if data_type == self.META:
            return df
        df = df.convert_dtypes()

        column_mappings = self.DATA_TYPES[data_type]["column_map"]
        column_types = {
            c["slug"]: c["type"] for c in column_mappings if c["slug"] in df.columns
        }

        for col, dtype in column_types.items():
            # Ensure that these numbers are round to nearest integer
            if "int" in dtype.lower():
                with suppress(TypeError):
                    df[col] = df[col].round().astype(dtype)
            else:
                df[col] = df[col].astype(dtype)

        return df

    def __getattr__(self, name):
        """Dynamically handle property fetching for data types."""
        parent_attr = getattr(super(), name, None)
        if parent_attr is not None:
            return parent_attr
        else:
            if name in self.data_groups:
                return self._fetch_group(group_name=name)
            elif name in self.DATA_TYPES:
                return self._load_fetch(name)
            else:
                raise AttributeError(
                    f"'{self.__class__.__name__}' object has no attribute '{name}'. "
                    f"Choose one of the following: {list(self.DATA_TYPES.keys()) + self.data_groups}"
                )
