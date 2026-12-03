import asyncio
import gzip
import shutil
import tempfile
import unittest
from datetime import datetime
from io import BytesIO, StringIO
from time import sleep, time

import aiohttp
import numpy as np
import pandas as pd
import pytz
from aiohttp import web
from aiohttp.test_utils import TestServer
from mock import MagicMock, NonCallableMagicMock, PropertyMock, patch
from pandas.testing import assert_frame_equal

from resdk.resources import AnnotationField, AnnotationValue, Sample
from resdk.tables import RNATables
from resdk.tables.base import BaseTables
from resdk.tables.qc import (
    QCTables,
    _mate_file_groups,
    general_multiqc_parser,
    histone_counts_percent,
    histone_gene_ids,
    macs_prepeak_parser,
    raw_counts_parser,
)

from .utils import server_resource


class TestTables(unittest.TestCase):
    def setUp(self):
        self.resolwe = MagicMock()
        self.resolwe.url = "https://server.com"

        self.sample = NonCallableMagicMock(spec=Sample)
        self.sample.id = 123
        self.sample.name = "Sample123"
        self.sample.modified = datetime(
            2020, 11, 1, 12, 15, 0, 0, tzinfo=pytz.UTC
        ).astimezone(pytz.timezone("Europe/Ljubljana"))
        self.af1 = server_resource(
            AnnotationField,
            id=1,
            resolwe=self.resolwe,
            name="PFS",
            group=dict(name="general"),
            type="DECIMAL",
        )
        self.av1 = server_resource(
            AnnotationValue,
            resolwe=self.resolwe,
            value=1,
            entity=self.sample,
            field=self.af1,
        )
        self.resolwe.annotation_value.filter.return_value = [
            self.av1,
        ]

        self.data = MagicMock()
        self.data.id = 12345
        self.data.sample.id = self.sample.id
        self.data.process.slug = "process-slug"
        self.data.output.__getitem__.side_effect = {
            "species": "Homo sapiens",
            "source": "ENSEMBL",
            "exp_type": "TPM",
        }.__getitem__

        self.orange_data = MagicMock()
        self.orange_data.id = 89
        self.orange_data.files.return_value = ["table.tsv"]
        self.orange_data.modified = datetime(
            2020, 9, 1, 12, 15, 0, 0, tzinfo=pytz.UTC
        ).astimezone(pytz.timezone("Europe/Ljubljana"))

        self.ann_value = MagicMock()
        self.ann_value.id = 1024
        self.ann_value.modified = datetime(
            2020, 9, 2, 12, 15, 0, 0, tzinfo=pytz.UTC
        ).astimezone(pytz.timezone("Europe/Ljubljana"))

        self.collection = MagicMock()
        self.collection.slug = "slug"
        self.collection.name = "Name"
        self.collection.samples.filter().iterate = self.web_request([self.sample])
        self.collection.data.filter().iterate = self.web_request([self.data])
        self.collection.resolwe = self.resolwe

        self.relation = MagicMock()
        self.relation.modified = datetime(
            2020, 10, 1, 12, 15, 0, 0, tzinfo=pytz.UTC
        ).astimezone(pytz.timezone("Europe/Ljubljana"))
        self.relation.category = "Category"
        self.relation.partitions = [
            {"id": 1, "entity": 123, "position": None, "label": "L1"}
        ]
        self.collection.relations.filter = self.web_request([self.relation])
        self.metadata_df = pd.DataFrame([[0]], index=[123], columns=["PFS"])

        self.expressions_df = pd.DataFrame(
            [[0, 1, 2], [1, 2, 3], [2, 3, 4]],
            index=["0", "1", "2"],
            columns=["ENSG001", "ENSG002", "ENSG003"],
        )

        self.gene_map = {"ENSG001": "GA", "ENSG002": "GB", "ENSG003": "GC"}

    @staticmethod
    def web_request(return_value):
        def slow(*args, **kwargs):
            sleep(0.1)
            return return_value

        return slow

    @patch("resdk.tables.base.cache_dir_resdk", MagicMock(return_value="/tmp/resdk/"))
    @patch("os.path.exists")
    def test_init(self, exists_mock):
        ct = RNATables(self.collection)

        self.assertIs(ct.collection, self.collection)
        self.assertEqual(ct.cache_dir, "/tmp/resdk/")
        exists_mock.assert_called_with("/tmp/resdk/")

        # using different cache dir
        ct = RNATables(self.collection, cache_dir="/tmp/cache_dir/")
        self.assertEqual(ct.cache_dir, "/tmp/cache_dir/")
        exists_mock.assert_called_with("/tmp/cache_dir/")

    def test_heterogeneous_collections(self):
        """Test detecton of heterogeneous collections.

        Check is done in __init__, so it is sufficient to initialize
        RNATables with an appropriate collection.
        """
        # Different processes
        data2 = MagicMock()
        data2.id = 12345
        data2.process.slug = "process-slug2"
        data2.output.__getitem__.side_effect = {"source": "ENSEMBL"}.__getitem__
        self.collection.data.filter().iterate = self.web_request([self.data, data2])

        with self.assertRaisesRegex(ValueError, r"Expressions of all samples.*"):
            RNATables(self.collection)

        # Different source
        data2 = MagicMock()
        data2.id = 12345
        data2.process.slug = "process-slug"
        data2.output.__getitem__.side_effect = {"source": "GENCODE"}.__getitem__
        self.collection.data.filter().iterate = self.web_request([self.data, data2])

        with self.assertRaisesRegex(ValueError, r"Alignment of all samples.*"):
            RNATables(self.collection)

    @patch.object(RNATables, "_load_fetch")
    def test_meta(self, load_mock):
        load_mock.side_effect = self.web_request(self.metadata_df)

        ct = RNATables(self.collection)
        t = time()
        meta = ct.meta
        self.assertTrue(time() - t > 0.1)
        self.assertIs(meta, self.metadata_df)
        load_mock.assert_called_with(RNATables.META)

        # use cache
        t = time()
        meta = ct.meta
        self.assertTrue(time() - t < 0.1)
        self.assertIs(meta, self.metadata_df)

    @patch.object(RNATables, "_load_fetch")
    def test_qc(self, load_mock):
        qc_df = pd.DataFrame(
            [[None, 30], [12, 42]],
            index=["0", "1"],
            columns=["total_read_count_raw", "total_read_count_trimmed"],
        )
        load_mock.side_effect = self.web_request(qc_df)

        ct = RNATables(self.collection)
        t = time()
        meta = ct.meta
        self.assertTrue(time() - t > 0.1)
        self.assertIs(meta, qc_df)
        load_mock.assert_called_with(RNATables.META)

        # use cache
        t = time()
        meta = ct.meta
        self.assertTrue(time() - t < 0.1)
        self.assertIs(meta, qc_df)

    @patch.object(RNATables, "_load_fetch")
    def test_exp(self, load_mock):
        load_mock.side_effect = self.web_request(self.expressions_df)

        ct = RNATables(self.collection)
        t = time()
        exp = ct.exp
        self.assertTrue(time() - t > 0.1)
        self.assertIs(exp, self.expressions_df)
        load_mock.assert_called_with(RNATables.EXP)
        self.assertListEqual(ct.gene_ids, ["ENSG001", "ENSG002", "ENSG003"])

        # use cache
        t = time()
        exp = ct.exp
        self.assertTrue(time() - t < 0.1)
        self.assertIs(exp, self.expressions_df)

    @patch.object(RNATables, "_load_fetch")
    def test_rc(self, load_mock):
        load_mock.side_effect = self.web_request(self.expressions_df)

        ct = RNATables(self.collection)
        t = time()
        rc = ct.rc
        self.assertTrue(time() - t > 0.1)
        self.assertIs(rc, self.expressions_df)
        load_mock.assert_called_with(RNATables.RC)
        self.assertListEqual(ct.gene_ids, ["ENSG001", "ENSG002", "ENSG003"])

        # use cache
        t = time()
        rc = ct.rc
        self.assertTrue(time() - t < 0.1)
        self.assertIs(rc, self.expressions_df)

    @patch.object(RNATables, "_mapping")
    def test_readable_columns(self, mapping_mock):
        mapping_mock.side_effect = self.web_request(self.gene_map)

        ct = RNATables(self.collection)
        with self.assertRaises(ValueError):
            mapping = ct.readable_columns

        ct = RNATables(self.collection)
        ct.gene_ids = ["ENSG001", "ENSG002", "ENSG003"]
        t = time()
        mapping = ct.readable_columns
        self.assertTrue(time() - t > 0.1)
        mapping_mock.assert_called_with(
            ["ENSG001", "ENSG002", "ENSG003"], "ENSEMBL", "Homo sapiens"
        )
        self.assertIs(mapping, self.gene_map)

        # test if use case works
        new_exp = self.expressions_df.rename(columns=ct.readable_columns)
        self.assertListEqual(new_exp.columns.tolist(), ["GA", "GB", "GC"])

        # use cache
        t = time()
        mapping = ct.readable_columns
        self.assertTrue(time() - t < 0.1)
        self.assertIs(mapping, self.gene_map)

    def test_metadata_version(self):
        self.collection.samples.get = self.web_request(self.sample)
        self.collection.relations.get = self.web_request(self.relation)
        self.collection.data.get = self.web_request(self.orange_data)
        self.collection.resolwe.annotation_value.get = self.web_request(self.ann_value)

        ct = RNATables(self.collection)
        version = ct._metadata_version
        self.assertEqual(version, str(hash("2020-11-01T12:15:00Z")))

        # use cache
        t = time()
        version = ct._metadata_version
        self.assertTrue(time() - t < 0.1)

        self.collection.samples.get = MagicMock(side_effect=LookupError())
        ct1 = RNATables(self.collection)
        with self.assertRaises(ValueError):
            version = ct1._metadata_version

    def test_data_version(self):
        ct = RNATables(self.collection)
        version = ct._data_version
        self.assertEqual(version, str(hash(tuple([12345]))))

        # use cache
        t = time()
        version = ct._data_version
        self.assertTrue(time() - t < 0.1)

        self.collection.data.filter().iterate = MagicMock(return_value=[])
        ct = RNATables(self.collection)
        with self.assertRaises(ValueError):
            version = ct._data_version

    @patch("resdk.tables.base.cache_dir_resdk", MagicMock(return_value="/tmp/resdk/"))
    @patch("resdk.tables.base.load_pickle")
    @patch("resdk.tables.base.save_pickle")
    @patch.object(RNATables, "_download_metadata")
    @patch.object(RNATables, "_download_data")
    def test_load_fetch(self, data_mock, meta_mock, save_mock, load_mock):
        data_mock.return_value = self.expressions_df
        meta_mock.return_value = self.metadata_df
        load_mock.return_value = None

        self.collection.samples.get = self.web_request(self.sample)
        self.collection.relations.get = self.web_request(self.relation)
        self.collection.data.get = self.web_request(self.orange_data)
        self.collection.resolwe.annotation_value.get = self.web_request(self.ann_value)
        ct = RNATables(self.collection)
        data = ct._load_fetch(RNATables.META)
        self.assertIs(data, self.metadata_df)
        save_mock.assert_called_with(
            self.metadata_df,
            f"/tmp/resdk/slug_meta_None_None_{str(hash('2020-11-01T12:15:00Z'))}.pickle",
        )

        save_mock.reset_mock()
        data = ct._load_fetch(RNATables.EXP)
        self.assertIs(data, self.expressions_df)
        data_mock.assert_called_with(RNATables.EXP)
        save_mock.assert_called_with(
            self.expressions_df,
            f"/tmp/resdk/slug_exp_None_None_{str(hash((12345,)))}.pickle",
        )

        data_mock.reset_mock()
        save_mock.reset_mock()
        data = ct._load_fetch(RNATables.RC)
        self.assertIs(data, self.expressions_df)
        data_mock.assert_called_with(RNATables.RC)
        save_mock.assert_called_with(
            self.expressions_df,
            f"/tmp/resdk/slug_rc_None_None_{str(hash((12345,)))}.pickle",
        )

        data_mock.reset_mock()
        load_mock.return_value = self.expressions_df
        data = ct._load_fetch(RNATables.EXP)
        self.assertIs(data, self.expressions_df)
        data_mock.assert_not_called()

    def test_get_descriptors(self):
        ct = RNATables(self.collection)
        anns = ct._get_annotations()

        expected = pd.DataFrame([1], columns=["general.PFS"], index=[123], dtype=float)
        expected.index.name = "sample_id"

        assert_frame_equal(anns, expected, check_names=False)

    def test_get_relations(self):
        ct = RNATables(self.collection)
        relations = ct._get_relations()

        expected = pd.DataFrame(["L1"], columns=["Category"], index=[123], dtype=object)
        expected.index.name = "sample_id"

        assert_frame_equal(relations, expected)

    def test_get_relations_partial_coverage(self):
        other = NonCallableMagicMock(spec=Sample)
        other.id = 456
        self.relation.partitions = [
            {"id": 1, "entity": 123, "position": 10, "label": "L1"},
            {"id": 2, "entity": 999, "position": None, "label": "Outside"},
        ]
        ct = RNATables(self.collection)
        with patch.object(
            RNATables,
            "_samples",
            new_callable=PropertyMock,
            return_value=[self.sample, other],
        ):
            relations = ct._get_relations()

        # A sample without a partition is missing; a partition of a sample that
        # is not in the table is dropped.
        expected = pd.DataFrame(
            ["L1 / 10", np.nan], columns=["Category"], index=[123, 456], dtype=object
        )
        expected.index.name = "sample_id"

        assert_frame_equal(relations, expected)

    def test_get_orange_object(self):
        # Orange Data is found ad-hoc
        self.collection.data.get = self.web_request(self.orange_data)
        ct = RNATables(self.collection)
        obj = ct._get_orange_object()
        self.assertEqual(obj, self.orange_data)

    def test_get_orange_data(self):
        response = MagicMock()
        response.content = b"mS#Sample ID\tCol1\n123\t42"
        self.collection.resolwe.session.get.return_value = response
        self.collection.data.get = self.web_request(self.orange_data)

        ct = RNATables(self.collection)
        orange_data = ct._get_orange_data()

        expected = pd.DataFrame([42], columns=["Col1"], index=[123])
        expected.index.name = "sample_id"

        assert_frame_equal(orange_data, expected)

    @patch.object(RNATables, "_get_annotations")
    @patch.object(RNATables, "_get_relations")
    @patch.object(RNATables, "_get_orange_data")
    def test_download_metadata(self, orange_mock, relations_mock, annotations_mock):
        annotations_mock.return_value = self.metadata_df
        relations_mock.return_value = pd.DataFrame(
            [["A"]], index=[123], columns=["Replicate"]
        )
        orange_mock.return_value = pd.DataFrame(
            [["X"]], index=[123], columns=["Clinical"]
        )

        ct = RNATables(self.collection)
        meta = ct._download_metadata()

        expected_content = [[0, "A", "X"]]
        expected_columns = ["PFS", "Replicate", "Clinical"]
        expected_meta = pd.DataFrame(
            expected_content, columns=expected_columns, index=[123]
        )
        expected_meta.index.name = "sample_id"

        assert_frame_equal(meta, expected_meta)

    def test_get_data_uri(self):
        self.data.files.return_value = ["exp_file.csv"]

        ct = RNATables(self.collection)
        file_url = ct._get_data_uri(self.data, RNATables.EXP)
        self.assertEqual(file_url, "12345/exp_file.csv")

        self.data.files.return_value = []
        with self.assertRaises(LookupError):
            file_url = ct._get_data_uri(self.data, RNATables.EXP)

        self.data.files.return_value = ["exp_file1.csv", "exp_file2.csv"]
        with self.assertRaises(LookupError):
            file_url = ct._get_data_uri(self.data, RNATables.EXP)

    @patch("resdk.tables.base.cache_dir_resdk", MagicMock(return_value="/tmp/resdk/"))
    @patch("resdk.tables.base.load_pickle")
    @patch("resdk.tables.base.save_pickle")
    @patch.object(RNATables, "_download_mapping")
    def test_mapping(self, download_mock, save_mock, load_mock):
        load_mock.return_value = None
        download_mock.return_value = self.gene_map

        ct = RNATables(self.collection)
        mapping = ct._mapping(
            ["ENSG001", "ENSG002", "ENSG003"], "ENSEMBL", "Homo sapiens"
        )
        self.assertDictEqual(mapping, self.gene_map)
        self.assertListEqual(
            sorted(download_mock.call_args[0][0]), ["ENSG001", "ENSG002", "ENSG003"]
        )
        save_mock.assert_called_with(
            self.gene_map, "/tmp/resdk/ENSEMBL_Homo sapiens.pickle", override=True
        )

        # download only missing values
        download_mock.reset_mock()
        load_mock.return_value = {"ENSG002": "GB", "ENSG003": "GC"}
        mapping = ct._mapping(
            ["ENSG001", "ENSG002", "ENSG003"], "ENSEMBL", "Homo sapiens"
        )
        self.assertDictEqual(mapping, self.gene_map)
        self.assertListEqual(sorted(download_mock.call_args[0][0]), ["ENSG001"])

    def test_download_mapping(self):
        def create_feature(fid, name):
            m = MagicMock(feature_id=fid)
            # name can't be set on initialization
            m.name = name
            return m

        self.resolwe.feature.filter.return_value = [
            create_feature(fid, name) for fid, name in self.gene_map.items()
        ]

        ct = RNATables(self.collection)
        mapping = ct._download_mapping(
            ["ENSG001", "ENSG002", "ENSG003"], "ENSEMBL", "Homo sapiens"
        )

        self.resolwe.feature.filter.assert_called_once()
        self.resolwe.feature.filter.assert_called_once_with(
            source="ENSEMBL",
            species="Homo sapiens",
            feature_id__in=["ENSG001", "ENSG002", "ENSG003"],
        )
        self.assertDictEqual(mapping, self.gene_map)


class TestRequestHeaders(unittest.TestCase):
    def setUp(self):
        self.tables = MagicMock()
        self.tables.resolwe.url = "https://Genialis.example:443"
        self.tables.resolwe.auth = MagicMock(token="token")

    def test_token_for_resolwe_host(self):
        headers = BaseTables._request_headers(
            self.tables, "https://genialis.example/data/1/file"
        )
        self.assertEqual(headers, {"Authorization": "Bearer token"})

    def test_no_token_for_other_origins(self):
        for url in (
            "https://storage.example/signed",
            "http://genialis.example/data/1/file",
            "https://genialis.example:8443/data/1/file",
        ):
            self.assertEqual(BaseTables._request_headers(self.tables, url), {})

    def test_token_for_https_upgrade(self):
        self.tables.resolwe.url = "http://genialis.example"
        headers = BaseTables._request_headers(self.tables, "https://genialis.example/f")
        self.assertEqual(headers, {"Authorization": "Bearer token"})

    def test_anonymous_sends_no_header(self):
        self.tables.resolwe.auth = MagicMock(token=None)
        headers = BaseTables._request_headers(
            self.tables, "https://genialis.example/data/1/file"
        )
        self.assertEqual(headers, {})


class TestTokenRenewalBeforeDownload(unittest.TestCase):
    @patch("resdk.tables.base.save_pickle")
    @patch("resdk.tables.base.load_pickle", return_value=None)
    def test_token_is_renewed_before_the_event_loop_starts(self, load, save):
        calls = []

        class Auth:
            @property
            def token(self):
                calls.append("token")
                return "a1"

        tables = MagicMock(META="meta")
        tables.resolwe.auth = Auth()
        with patch(
            "resdk.tables.base.asyncio.run",
            side_effect=lambda coro: calls.append("run"),
        ) as run:
            BaseTables._load_fetch(tables, "exp")
        self.assertEqual(calls, ["token", "run"])
        run.call_args.args[0].close()


class TestFetch(unittest.IsolatedAsyncioTestCase):
    async def test_credentials_only_on_resolwe_hops(self):
        """A redirect chain to storage gets no credentials on any storage hop."""
        seen = []

        def handler(target):
            async def handle(request):
                seen.append(
                    (
                        request.host,
                        request.path,
                        request.headers.get("Cookie"),
                        request.headers.get("Authorization"),
                    )
                )
                if target:
                    # A cookie set on the way must not reach the next host.
                    raise web.HTTPFound(
                        target(request), headers={"Set-Cookie": "csrftoken=new"}
                    )
                return web.Response(body=b"content")

            return handle

        storage_app = web.Application()
        storage_app.router.add_get("/signed", handler(lambda r: "/final"))
        storage_app.router.add_get("/final", handler(None))
        # localhost, not 127.0.0.1: aiohttp stores no cookies for IP hosts.
        storage = TestServer(storage_app, host="localhost")
        await storage.start_server()
        self.addAsyncCleanup(storage.close)

        resolwe_app = web.Application()
        resolwe_app.router.add_get(
            "/data/1/file", handler(lambda r: str(storage.make_url("/signed")))
        )
        resolwe = TestServer(resolwe_app, host="localhost")
        await resolwe.start_server()
        self.addAsyncCleanup(resolwe.close)

        tables = MagicMock()
        tables.resolwe.url = str(resolwe.make_url("/"))
        tables.resolwe.auth = MagicMock(token="token")
        tables._request_headers = lambda url: BaseTables._request_headers(tables, url)

        async with BaseTables._download_session() as session:
            content = await BaseTables._fetch(
                tables, session, str(resolwe.make_url("/data/1/file"))
            )

        self.assertEqual(content, b"content")
        self.assertEqual(
            [path for _, path, _, _ in seen], ["/data/1/file", "/signed", "/final"]
        )
        self.assertEqual(seen[0][2:], (None, "Bearer token"))
        for _, _, cookie, authorization in seen[1:]:
            self.assertIsNone(cookie)
            self.assertIsNone(authorization)

    async def test_error_does_not_show_credentials(self):
        """A failed download raises an error without the request headers."""
        app = web.Application()
        app.router.add_get("/data/1/file", lambda request: web.Response(status=401))
        server = TestServer(app, host="localhost")
        await server.start_server()
        self.addAsyncCleanup(server.close)

        tables = MagicMock()
        tables.resolwe.url = str(server.make_url("/"))
        tables.resolwe.auth = MagicMock(token="secret-token")
        tables._request_headers = lambda url: BaseTables._request_headers(tables, url)
        tables._download_error = BaseTables._download_error

        async with BaseTables._download_session() as session:
            with self.assertRaises(aiohttp.ClientResponseError) as raised:
                await BaseTables._fetch(
                    tables, session, str(server.make_url("/data/1/file"))
                )

        self.assertEqual(raised.exception.status, 401)
        self.assertNotIn("secret-token", repr(raised.exception))


class WideTables(BaseTables):
    """Minimal table class with the default wide table assembly."""

    process_type = "data:test:"
    data_type_to_field_name = {"values": "values"}

    def _parse_file(self, file_obj, sample_id, data_type):
        raise NotImplementedError("Downloaded files are mocked in tests.")


class TestBaseTablesDownloadData(unittest.TestCase):
    def setUp(self):
        self.cache_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.cache_dir)

    @patch("resdk.tables.base.EXP_ASYNC_CHUNK_SIZE", 2)
    @patch.object(WideTables, "_download_session")
    @patch.object(WideTables, "_get_data_urls")
    @patch.object(WideTables, "_data", new_callable=PropertyMock)
    def test_download_data_merges_chunks_into_wide_table(
        self, data_mock, urls_mock, download_session_mock
    ):
        parsed = {
            3: pd.Series({"g1": 1.0, "g2": 2.0}, name=3),
            1: pd.Series({"g2": 3.0, "g3": 4.0}, name=1),
            2: pd.Series({"g1": 5.0}, name=2),
        }
        data = []
        for sample_id in parsed:
            datum = MagicMock()
            datum.id = sample_id + 1000
            datum.sample.id = sample_id
            datum.files.return_value = ["values.tsv"]
            data.append(datum)
        data_mock.return_value = data
        urls_mock.side_effect = lambda uris: {uri: f"url/{uri}" for uri in uris}

        async def download_file(self, url, session, sample_id, data_type):
            return parsed[sample_id]

        tables = WideTables(MagicMock(), cache_dir=self.cache_dir)
        with patch.object(WideTables, "_download_file", download_file):
            df = asyncio.run(tables._download_data("values"))

        # Samples 3 and 1 are in the first chunk, sample 2 in the second.
        self.assertEqual(urls_mock.call_count, 2)
        expected = pd.DataFrame(
            {
                "g1": [np.nan, 5.0, 1.0],
                "g2": [3.0, np.nan, 2.0],
                "g3": [4.0, np.nan, np.nan],
            },
            index=pd.Index([1, 2, 3], name="sample_id"),
        )
        assert_frame_equal(df, expected)


class TestMateFileGroups(unittest.TestCase):
    def test_paired_end(self):
        # The reads object merges lanes into one file per mate on its output.
        reads_output = {
            "fastq": [{"file": "sampleA_R1.fastq.gz"}],
            "fastq2": [{"file": "sampleA_R2.fastq.gz"}],
        }
        self.assertEqual(
            _mate_file_groups(reads_output),
            [["sampleA_R1"], ["sampleA_R2"]],
        )

    def test_single_end(self):
        reads_output = {"fastq": [{"file": "sampleB.fastq.gz"}]}
        self.assertEqual(
            _mate_file_groups(reads_output),
            [["sampleB"]],
        )


class TestFragmentCounts(unittest.TestCase):
    # ``fastqc_raw-total_sequences`` is reported in millions and scaled by 1e6
    # by GENERAL_FASTQ_MAP, so a value of 10 corresponds to 10_000_000 reads.
    RAW_COLUMN = "fastqc_raw-total_sequences"

    def _parse(self, rows, fastq_names_per_mate):
        from resdk.tables.qc_mappings import GENERAL_FASTQ_MAP

        lines = [f"Sample\t{self.RAW_COLUMN}"]
        lines += [f"{name}\t{value}" for name, value in rows]
        return general_multiqc_parser(
            file_object=StringIO("\n".join(lines)),
            name=123,
            column_map=GENERAL_FASTQ_MAP,
            fastq_names_per_mate=fastq_names_per_mate,
        )

    def test_paired_end_sums_per_mate(self):
        # MultiQC labels rows as "<sample name> | <mate name>"; only the part
        # after the "|" is matched to the reads object output file names.
        series = self._parse(
            rows=[
                ("sampleA | sampleA_L001_R1", 10),
                ("sampleA | sampleA_L002_R1", 5),
                ("sampleA | sampleA_L001_R2", 10),
                ("sampleA | sampleA_L002_R2", 5),
            ],
            fastq_names_per_mate=[
                ["sampleA_L001_R1", "sampleA_L002_R1"],
                ["sampleA_L001_R2", "sampleA_L002_R2"],
            ],
        )
        # Per-mate totals are 15M each; their mean is the fragment (pair) count.
        self.assertEqual(series["estimated_fragment_count_raw"], 15_000_000)

    def test_single_end_sums_all_lanes(self):
        series = self._parse(
            rows=[
                ("sampleB | sampleB_L001", 8),
                ("sampleB | sampleB_L002", 2),
            ],
            fastq_names_per_mate=[["sampleB_L001", "sampleB_L002"]],
        )
        self.assertEqual(series["estimated_fragment_count_raw"], 10_000_000)


class TestHistoneContent(unittest.TestCase):
    def test_histone_gene_ids(self):
        symbols = {
            "ENSG1": "H2AC1",
            "ENSG2": "H1-4",
            "ENSG3": "H4C16",
            # Replacement histones have polyadenylated mRNAs.
            "ENSG4": "H3-3A",
            "ENSG5": "H1-0",
            "ENSG6": "H2AZ1",
            # Pseudogene
            "ENSG7": "H2AC2P",
            "ENSG8": "GAPDH",
            # No symbol in the knowledge base
            "ENSG9": np.nan,
        }

        self.assertSetEqual(histone_gene_ids(symbols), {"ENSG1", "ENSG2", "ENSG3"})

    def test_percent_of_all_counts(self):
        counts = pd.Series([10, 20, 5, 100, 115], index=list("ABCDE"))

        self.assertAlmostEqual(histone_counts_percent(counts, {"A", "B", "C"}), 14.0)

    def test_missing_without_counts(self):
        counts = pd.Series([0, 0], index=["A", "B"])

        self.assertTrue(pd.isna(histone_counts_percent(counts, {"A"})))

    def test_missing_without_histone_genes(self):
        counts = pd.Series([10, 20], index=["A", "B"])

        self.assertTrue(pd.isna(histone_counts_percent(counts, {"C"})))

    def test_raw_counts_parser(self):
        content = gzip.compress(b"Gene\tExpression\nENSG1\t10\nENSG2\t0\n")

        counts = raw_counts_parser(BytesIO(content), name=123)

        self.assertEqual(counts.name, 123)
        self.assertDictEqual(counts.to_dict(), {"ENSG1": 10, "ENSG2": 0})


class TestQCTablesHistoneContent(unittest.TestCase):
    def setUp(self):
        self.cache_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cache_dir)

        def multiqc(sample_id):
            data = MagicMock()
            data.sample.id = sample_id
            return data

        human = {"species": "Homo sapiens", "source": "ENSEMBL"}
        self.expressions = {
            1: (11, {**human, "rc": {"file": "s1_rc.tab.gz"}}),
            2: (
                12,
                {"species": "Mus musculus", "source": "ENSEMBL", "rc": {"file": "x"}},
            ),
            # An expression object without raw counts
            3: (13, human),
            # Sample 4 has no expression object.
        }
        self.multiqc_data = [multiqc(sample_id) for sample_id in [1, 2, 3, 4]]

    @patch.object(QCTables, "_fetch")
    @patch.object(QCTables, "_get_data_urls")
    @patch.object(QCTables, "_mapping")
    @patch.object(QCTables, "_oldest_inputs")
    @patch.object(QCTables, "_data", new_callable=PropertyMock)
    def test_download_histone_content(
        self, data_mock, inputs_mock, mapping_mock, urls_mock, fetch_mock
    ):
        data_mock.return_value = self.multiqc_data
        inputs_mock.return_value = self.expressions
        mapping_mock.return_value = {"G1": "H2AC1", "G2": "H3-3A", "G3": "H4C1"}
        urls_mock.side_effect = lambda uris: {uri: f"https://s3/{uri}" for uri in uris}
        fetch_mock.return_value = gzip.compress(
            b"Gene\tExpression\nG1\t10\nG2\t20\nG3\t5\nG4\t215\n"
        )

        qt = QCTables(MagicMock(), cache_dir=self.cache_dir)
        df = asyncio.run(qt._download_data(QCTables.HISTONE_CONTENT))

        inputs_mock.assert_called_once_with("data:expression:")
        # Only the human sample with raw counts is downloaded.
        self.assertListEqual(list(urls_mock.call_args.args[0]), ["11/s1_rc.tab.gz"])
        fetch_mock.assert_called_once()
        mapping_mock.assert_called_once_with(
            ["G1", "G2", "G3", "G4"], "ENSEMBL", "Homo sapiens"
        )
        self.assertListEqual(df.columns.tolist(), ["histone_counts_percent"])
        self.assertListEqual(df.index.tolist(), [1, 2, 3, 4])
        # H2AC1 and H4C1 out of 250 counts
        self.assertAlmostEqual(df.loc[1, "histone_counts_percent"], 6.0)
        self.assertTrue(df.loc[[2, 3, 4], "histone_counts_percent"].isna().all())

    def test_rnaseq_group_includes_histone_content(self):
        self.assertIn(
            QCTables.RNASEQ_GROUP,
            QCTables.DATA_TYPES[QCTables.HISTONE_CONTENT]["groups"],
        )


class TestMacsPrepeakParser(unittest.TestCase):
    def test_percentage_columns_become_fractions(self):
        from resdk.tables.qc_mappings import MACS_PREPEAK_MAP

        lines = [
            "Sample\tTOTAL_READS\tMAPPED_PERCENTAGE\tNRF",
            "sampleA\t1000\t95.5%\t0.9",
            "Background of sampleA\t2000\t80%\t0.8",
        ]
        series = macs_prepeak_parser(
            file_object=StringIO("\n".join(lines)),
            name=123,
            column_map=MACS_PREPEAK_MAP,
            sample_name="sampleA",
        )

        self.assertEqual(series.name, 123)
        self.assertAlmostEqual(series["case_prepeak_mapped_percentage"], 0.955)
        self.assertAlmostEqual(series["control_prepeak_mapped_percentage"], 0.8)
        self.assertEqual(series["case_prepeak_total_reads"], 1000)
        self.assertEqual(series["control_prepeak_total_reads"], 2000)
        self.assertAlmostEqual(series["control_prepeak_nrf"], 0.8)

    def test_missing_percentage_cell_stays_missing(self):
        from resdk.tables.qc_mappings import MACS_PREPEAK_MAP

        lines = [
            "Sample\tTOTAL_READS\tMAPPED_PERCENTAGE",
            "sampleA\t1000\t95.5%",
            "Background of sampleA\t2000\t",
        ]
        series = macs_prepeak_parser(
            file_object=StringIO("\n".join(lines)),
            name=123,
            column_map=MACS_PREPEAK_MAP,
            sample_name="sampleA",
        )

        self.assertAlmostEqual(series["case_prepeak_mapped_percentage"], 0.955)
        self.assertTrue(pd.isna(series["control_prepeak_mapped_percentage"]))
