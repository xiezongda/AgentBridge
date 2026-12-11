import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from workbench import paper_style_sources as sources


JOURNAL = "Applied Surface Science"


def _paper(number):
    return (
        f"Surface-growth benchmark {number}",
        [f"{JOURNAL} 700 (2026)\nhttps://doi.org/10.1234/surface{number}\nA B S T R A C T\nA thin-film study.\n"
         "1. Introduction\n" + "We compare changes in film growth under controlled conditions. " * 20,
         "2. Results and discussion\n" + "The measured trend depends on the preparation conditions. " * 30],
    )


class PaperStyleSourcesTests(unittest.TestCase):
    def test_local_full_texts_skip_oa_queries_and_keep_refs_metadata_only(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            refs = project / "raw" / "refs"
            refs.mkdir(parents=True)
            for number in (1, 2, 3):
                path = (project / "refs" if number == 3 else refs) / f"{number}.PDF"
                path.parent.mkdir(exist_ok=True)
                path.touch()
                os.utime(path, (number, number))
            (project / "raw" / "99.PDF").touch()
            (project / "references.md").write_text(f"Title. {JOURNAL}. DOI: 10.1234/references\n", encoding="utf-8")

            with (patch.object(sources, "_pdf_document", side_effect=lambda path: _paper(path.stem)),
                  patch.object(sources._Reader, "json", side_effect=sources._SourceError("HTTP 403")) as request):
                receipt = sources.collect_paper_style_sources(project, JOURNAL, benchmarks=["raw/refs/1.PDF"])

            self.assertEqual(request.call_count, 1)
            self.assertEqual(receipt["target_journal_full_text_count"], 3)
            self.assertEqual([sample["source"] for sample in receipt["samples"]],
                             ["benchmark_pdf", "project_pdf", "project_pdf", "references.md"])
            self.assertEqual([Path(sample["location"]).name for sample in receipt["samples"][:3]],
                             ["1.PDF", "3.PDF", "2.PDF"])
            self.assertIn("proxy", receipt["local_source_order"]["project_pdf"])
            self.assertEqual(receipt["samples"][-1]["coverage"], "metadata_only")
            self.assertFalse(receipt["samples"][-1]["sections"])
            abstract = receipt["samples"][0]["sections"][1]
            self.assertEqual((abstract["section"], abstract["page"]), ("Abstract", 1))
            self.assertTrue(any(part["excerpt"] == "end" and part["page"] == 2
                                for part in receipt["samples"][0]["sections"]))

    def test_fallback_reads_oa_bodies_but_deduplicates_preprint_title(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            attachment = project / "attachment.pdf"
            wrong_attachment = project / "unrelated.pdf"
            pmc = (
                "<article><body>"
                "<sec id='s1'><title>Methods</title><p>" + "Representative methods. " * 25 + "</p></sec>"
                "<sec id='s2'><title>Results</title><p>" + "Representative results. " * 25 + "</p></sec>"
                "</body></article>"
            ).encode()
            arxiv = f"""<feed xmlns='http://www.w3.org/2005/Atom' xmlns:a='http://arxiv.org/schemas/atom'>
                <entry><id>https://arxiv.org/abs/2512.12345v1</id><title>Surface growth benchmark 1</title>
                <a:journal_ref>{JOURNAL} 700 (2026)</a:journal_ref></entry>
                <entry><id>https://arxiv.org/abs/2512.23456</id><title>Third benchmark</title>
                <a:journal_ref>{JOURNAL} 700 (2026)</a:journal_ref></entry></feed>""".encode()

            def get_json(reader, url, params=None, *, local=False):
                if url.endswith("/items/top"):
                    self.assertEqual(params, {"itemType": "journalArticle", "sort": "date", "direction": "desc"})
                    return [{"data": {"key": "ABC12345", "title": "Surface-growth benchmark 1",
                                      "DOI": "10.1234/surface1", "publicationTitle": JOURNAL, "date": "2026-01-01"}}]
                if url.endswith("/children"):
                    return [{"data": {"key": "SUPP0001", "title": "Supplementary material",
                                      "contentType": "application/pdf"}},
                            {"data": {"key": "WRONG001", "contentType": "application/pdf"}},
                            {"data": {"key": "DEF67890", "contentType": "application/pdf"}}]
                if url.endswith("/sources"):
                    return {"results": [{"id": "https://openalex.org/S123", "type": "journal", "display_name": JOURNAL}]}
                if url.endswith("/works"):
                    return {"results": [{"id": "https://openalex.org/W123", "doi": "10.1234/abstract",
                                         "title": "Indexed abstract", "abstract_inverted_index": {"Abstract": [0]},
                                         "primary_location": {"source": {"display_name": JOURNAL}}}]}
                if url.endswith("/search"):
                    return {"resultList": {"result": [{"title": "Second benchmark", "journalTitle": JOURNAL,
                                                        "doi": "10.1234/surface2", "isOpenAccess": "Y", "pmcid": "PMC12345"}]}}
                self.fail(f"Unexpected JSON request {url}")

            pdf_downloads = []

            def get_bytes(reader, url, params=None, *, local=False, source_url=False):
                if "WRONG001" in url:
                    return wrong_attachment.as_uri().encode()
                if "DEF67890" in url:
                    return attachment.as_uri().encode()
                if url.endswith("/fullTextXML"):
                    return pmc
                if url == sources._ARXIV:
                    return arxiv
                if source_url:
                    pdf_downloads.append(url)
                    return b"%PDF- third benchmark"
                self.fail(f"Unexpected byte request {url}")

            def pdf_document(value):
                return _paper(3 if isinstance(value, bytes) else (99 if value == wrong_attachment else 1))

            with (patch.object(sources._Reader, "json", get_json), patch.object(sources._Reader, "bytes", get_bytes),
                  patch.object(sources, "_pdf_document", side_effect=pdf_document)):
                receipt = sources.collect_paper_style_sources(project, JOURNAL)

            self.assertEqual(pdf_downloads, ["https://arxiv.org/pdf/2512.23456"])
            self.assertEqual(receipt["full_text_count"], 3)
            self.assertEqual(receipt["target_journal_full_text_count"], 2)
            self.assertEqual(receipt["coverage_counts"], {"full_text": 3, "abstract_only": 1})
            by_source = {sample["source"]: sample for sample in receipt["samples"]}
            self.assertEqual(by_source["zotero"]["publication_date"], "2026-01-01")
            self.assertEqual(by_source["zotero"]["location"], str(attachment))
            self.assertTrue(any("10.1234/surface99" in entry["message"] for entry in receipt["diagnostics"]))
            self.assertEqual(by_source["europe_pmc"]["sections"][0]["location"], "JATS body/s1")
            self.assertEqual(by_source["arxiv"]["version"], "submittedVersion")

    def test_unreadable_benchmark_and_exhausted_deadline_are_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(sources, "_pdf_document", return_value=("Scanned paper", [""])):
                receipt = sources.collect_paper_style_sources(folder, JOURNAL, benchmarks=["scanned.pdf"],
                                                              deadline=time.monotonic() - 1)

        self.assertEqual(receipt["samples"][0]["coverage"], "unreadable")
        self.assertIn("OCR", receipt["samples"][0]["coverage_note"])
        self.assertEqual(receipt["full_text_count"], 0)
        self.assertTrue(any("deadline" in entry["message"] for entry in receipt["diagnostics"]))

    def test_benchmark_journal_hint_does_not_verify_a_journal_match(self):
        title, pages = _paper(1)
        pages[0] = pages[0].replace(JOURNAL, "Other Journal")
        with tempfile.TemporaryDirectory() as folder:
            with (patch.object(sources, "_pdf_document", return_value=(title, pages)),
                  patch.object(sources._Reader, "json", side_effect=sources._SourceError("offline")),
                  patch.object(sources._Reader, "bytes", side_effect=sources._SourceError("offline"))):
                receipt = sources.collect_paper_style_sources(
                    folder, JOURNAL, benchmarks=[{"path": "benchmark.pdf", "journal": JOURNAL, "title": "Hint only"}],
                )
        sample, = receipt["samples"]
        self.assertEqual(sample["coverage"], "full_text")
        self.assertEqual(sample["journal_hint"], JOURNAL)
        self.assertEqual(sample["title_hint"], "Hint only")
        self.assertEqual(sample["title"], title)
        self.assertFalse(sample["journal_match"])
        self.assertEqual(receipt["target_journal_full_text_count"], 0)

    def test_title_collision_does_not_merge_distinct_dois(self):
        samples = []
        records = [
            sources._sample("openalex", f"record/{number}", title="Editorial",
                            doi=f"10.1234/edit{number}", journal=JOURNAL)
            for number in (1, 2)
        ]
        for sample in records:
            sources._add(samples, sample)
        sources._add(samples, sources._sample("arxiv", "preprint/unknown", title="Editorial"))
        self.assertEqual(samples, records)

    def test_opening_pages_alone_are_partial_text(self):
        sample = sources._sample("project_pdf", "opening-pages.pdf", journal=JOURNAL)
        pages = ["1. Introduction\n" + "The article starts here. " * 40,
                 "2. Methods\n" + "The procedure continues. " * 40]
        with patch.object(sources, "_pdf_document", return_value=("Paper excerpt", pages)):
            self.assertEqual(sources._read_pdf(sample, Path("opening-pages.pdf"), JOURNAL)["coverage"], "partial_text")

    def test_unresolved_benchmarks_leave_room_for_three_verified_target_papers(self):
        benchmarks = [
            {**sources._sample("benchmark_doi", f"benchmark/{number}"), "benchmark": True}
            for number in range(3)
        ]
        verified = [
            {**sources._sample("project_pdf", f"paper/{number}", journal=JOURNAL), "coverage": "full_text"}
            for number in range(5)
        ]
        selected = sources._select_samples([*benchmarks, *verified], JOURNAL)
        self.assertEqual(selected, [*benchmarks[:2], *verified[:3]])

    def test_oa_download_rejects_non_public_destination(self):
        with patch.object(sources.socket, "getaddrinfo", return_value=[(None, None, None, None, ("192.168.0.1", 443))]):
            with self.assertRaisesRegex(sources._SourceError, "non-public address"):
                sources._connect_public_address(("oa.invalid", 443), 1, None)

    def test_oa_connection_uses_the_address_it_validated(self):
        address = ("93.184.216.34", 443)
        records = [(sources.socket.AF_INET, sources.socket.SOCK_STREAM, 6, "", address)]
        with (patch.object(sources.socket, "getaddrinfo", return_value=records) as resolve,
              patch.object(sources.socket, "socket") as make_socket):
            connection = sources._connect_public_address(("publisher.invalid", 443), 1, None)
        resolve.assert_called_once()
        connection.connect.assert_called_once_with(address)
        self.assertIs(connection, make_socket.return_value)

    def test_transport_limit_retains_receipt_coverage_and_records_omissions(self):
        samples = []
        for number in range(5):
            sample = sources._sample("europe_pmc", "出处" * 1000, title=f"{number} 样本" * 200)
            sample["coverage"] = "full_text"
            sample["sections"] = [sources._excerpt(f"Section {index}", None, f"JATS body/sec{index}",
                                                    "文字🥼" * 400, "start") for index in range(80)]
            samples.append(sample)
        receipt = sources._bound_transport({"samples": samples, "metadata_sources": [], "coverage_gap": [],
                                            "diagnostics": [{"source": "europe_pmc", "message": "诊断" * 400}] * 70})

        self.assertLessEqual(sources._json_size(receipt), receipt["transport_budget"]["max_serialized_chars"])
        self.assertTrue(all(sample["coverage"] == "full_text" for sample in receipt["samples"]))
        self.assertGreater(receipt["transport_budget"]["sections_omitted"], 0)
        self.assertEqual(receipt["transport_budget"]["diagnostics_omitted"], 60)

    def test_zotero_attachment_with_mismatched_title_and_journal_without_doi_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            wrong_pdf = project / "wrong.pdf"
            wrong_pdf.touch()

            def get_json(reader, url, params=None, *, local=False):
                if url.endswith("/items/top"):
                    return [{"data": {"key": "ZOT12345", "title": "Kinetic Monte Carlo Film Growth",
                                      "DOI": "10.1234/kmc2026", "publicationTitle": JOURNAL, "date": "2026-02-01"}}]
                if url.endswith("/children"):
                    return [{"data": {"key": "ATT12345", "contentType": "application/pdf"}}]
                raise sources._SourceError("offline")

            def get_bytes(reader, url, params=None, *, local=False, source_url=False):
                if "ATT12345" in url:
                    return wrong_pdf.as_uri().encode()
                raise sources._SourceError("offline")

            unrelated_pages = [
                "Journal of Unrelated Biology 42 (2025)\nA B S T R A C T\nCell division.\n"
                "1. Introduction\n" + "Unrelated biological introduction text. " * 25,
                "2. Results and discussion\n" + "Unrelated biological results text. " * 25,
            ]
            with (patch.object(sources._Reader, "json", get_json),
                  patch.object(sources._Reader, "bytes", get_bytes),
                  patch.object(sources, "_pdf_document", return_value=("Completely Different Study", unrelated_pages))):
                receipt = sources.collect_paper_style_sources(project, JOURNAL)

        self.assertEqual(receipt["target_journal_full_text_count"], 0)
        self.assertEqual(receipt["full_text_count"], 0)
        self.assertTrue(any("do not match" in entry["message"] for entry in receipt["diagnostics"]))

    def test_pmc_methods_only_fragments_are_partial_text_and_do_not_stop_collection(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            fragment = (
                "<article><body><sec id='m1'><title>Methods</title><p>"
                + ("Experimental protocol detail text. " * 22)
                + "</p></sec></body></article>"
            ).encode()
            arxiv_called = []

            def get_json(reader, url, params=None, *, local=False):
                if url.endswith("/search"):
                    return {"resultList": {"result": [
                        {"title": f"PMC Fragment {idx}", "journalTitle": JOURNAL,
                         "doi": f"10.1234/frag{idx}", "isOpenAccess": "Y", "pmcid": f"PMC1000{idx}", "pubYear": "2026"}
                        for idx in range(1, 4)
                    ]}}
                raise sources._SourceError("offline")

            def get_bytes(reader, url, params=None, *, local=False, source_url=False):
                if url.endswith("/fullTextXML"):
                    return fragment
                if url == sources._ARXIV:
                    arxiv_called.append(url)
                    return b"<feed xmlns='http://www.w3.org/2005/Atom'></feed>"
                raise sources._SourceError("offline")

            with (patch.object(sources._Reader, "json", get_json),
                  patch.object(sources._Reader, "bytes", get_bytes)):
                receipt = sources.collect_paper_style_sources(project, JOURNAL)

        self.assertEqual(len(arxiv_called), 1)
        self.assertEqual(receipt["full_text_count"], 0)
        self.assertEqual(receipt["target_journal_full_text_count"], 0)
        self.assertEqual(receipt["coverage_counts"], {"partial_text": 3})

    def test_select_samples_prefers_recent_years_among_equal_quality_full_texts(self):
        candidates = []
        for year in (1990, 1991, 1992, 1993, 1994, 2026):
            sample = sources._sample("zotero", f"paper/{year}", title=f"Paper {year}",
                                     doi=f"10.1234/y{year}", journal=JOURNAL)
            sample["coverage"] = "full_text"
            sample["publication_year"] = year
            candidates.append(sample)
        selected = sources._select_samples(candidates, JOURNAL)
        years = [sample["publication_year"] for sample in selected]
        self.assertEqual(len(selected), 5)
        self.assertIn(2026, years)
        self.assertNotIn(1990, years)
        self.assertEqual(years[0], 2026)


if __name__ == "__main__":
    unittest.main()
