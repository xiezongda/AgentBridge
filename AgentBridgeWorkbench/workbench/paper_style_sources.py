"""Read-only, deterministic collection of samples for a target-journal style profile."""

from collections import Counter
from html import unescape
from http.client import HTTPSConnection
from importlib import import_module
import io
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener, url2pathname
import xml.etree.ElementTree as ET


_MIN_FULL_TEXTS = 3
_MAX_SAMPLES = 5
_SEARCH_RESULTS = 12
_EXCERPT_CHARS = 1250
_TRANSPORT_CHARS = 32000
_DEFAULT_TIMEOUT_S = 45
_MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
_ZOTERO = "http://127.0.0.1:23119/api/users/0"
_OPENALEX = "https://api.openalex.org"
_PMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
_ARXIV = "https://export.arxiv.org/api/query"
_ATOM = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_DOI = re.compile(r"10\.\d{4,9}/[^\s<>\"\[\]]+", re.I)
_ARTICLE_DOI_LINE = re.compile(r"(?im)^[ \t]*(?:https?://(?:dx\.)?doi\.org/|(?:article +)?doi\s*[:：]\s*)[^\r\n]+")
_SUPPLEMENT_NAME = re.compile(r"(?i)^\s*(?:supplement(?:al|ary)?(?:\b|_|material)|supporting[ _-]+information\b|suppinfo\b)")
_PDF_EXCERPT = re.compile(r"(?im)^[ \t]*(?:article preview|preview of (?:the|this) article|excerpt from (?:the|this) article)\b")
_HEADINGS = re.compile(
    r"^(?:[IVX]+[.):]?\s+|\d+(?:\.\d+)*[.)]?\s+)?"
    r"(abstract|introduction|background|materials and methods?|experimental(?: (?:methods?|details|section|procedure))?"
    r"|methodology|methods?|simulation (?:methods?|details)|computational (?:methods?|details)"
    r"|results(?: and discussion)?|discussion(?: and conclusions?)?|conclusions?(?: and outlook)?"
    r"|summary(?: and conclusions?)?|acknowledg(?:e)?ments?|references|bibliography)"
    r"\s*[.:]?\s*$", re.I,
)
_ABSTRACT_LINE = re.compile(r"^(?:a\s*b\s*s\s*t\s*r\s*a\s*c\s*t)\s*[:.—–-]\s*(.*)$", re.I)
_CAPTION = re.compile(r"^(Fig(?:ure)?\.?|Table)\s+[A-Z]?\d+[A-Za-z]?(?:[. :–—-]|$)", re.I)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_ISO_DATE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2}))?)?(?!\d)")
_SECTION_NUM_PREFIX = re.compile(r"^(?:[IVX]+[.):]?\s+|\d+(?:\.\d+)*[.)]?\s+)", re.I)
_NON_BODY_HEADINGS = frozenset({
    "opening page", "abstract", "article body", "references", "bibliography",
    "acknowledgments", "acknowledgements", "figure captions", "table captions",
})
_LATE_BODY_PREFIXES = ("results", "discussion", "conclusion", "summary", "结果", "讨论", "结论", "总结")
_COVERAGE_RANK = {"metadata_only": 0, "unreadable": 1, "abstract_only": 2, "partial_text": 3, "full_text": 4}
_VERSION_RANK = {"submittedVersion": 0, "unknown": 1, "acceptedVersion": 2, "publishedVersion": 3}


class _SourceError(ValueError):
    pass


def _clean(text):
    return " ".join(unescape(re.sub(r"</?[a-zA-Z][^>]*>", " ", str(text or ""))).split())


def _normalized(text):
    text = unicodedata.normalize("NFKC", _clean(text)).casefold()
    return " ".join(re.findall(r"[^\W_]+", text))


def _doi(value):
    match = _DOI.search(str(value or ""))
    if not match:
        return ""
    value = match.group().rstrip(".,;:")
    return value.rstrip(")").lower() if value.count(")") > value.count("(") else value.lower()


def _journal_in_text(journal, text):
    target = _normalized(journal).split()
    if not target:
        return False
    for line in text.splitlines():
        words = _normalized(line).split()
        if words[:len(target)] == target:
            tail = words[len(target):]
            if not tail or tail[0].isdigit() or tail[0] in {"journal", "vol", "volume", "issn", "doi"}:
                return True
    return False


def _title_matches_pdf(expected_title, pdf_title, first_page):
    expected_norm = _normalized(expected_title)
    if not expected_norm:
        return True
    pdf_norm = _normalized(pdf_title)
    page_norm = _normalized(first_page)
    if expected_norm in pdf_norm or expected_norm in page_norm:
        return True
    words = expected_norm.split()
    tokens = [word for word in words if len(word) >= 3] or words
    if not tokens:
        return True
    observed = set(pdf_norm.split()) | set(page_norm.split())
    overlap = sum(token in observed for token in tokens)
    return overlap >= max(1, (len(tokens) + 1) // 2)


def _has_early_and_late_body(headings):
    named_body = set()
    for heading in headings:
        cleaned = _SECTION_NUM_PREFIX.sub("", _clean(heading)).strip().casefold()
        if cleaned and cleaned not in _NON_BODY_HEADINGS:
            named_body.add(cleaned)
    early_body = any(not name.startswith(_LATE_BODY_PREFIXES) for name in named_body)
    late_body = any(name.startswith(_LATE_BODY_PREFIXES) for name in named_body)
    return early_body and late_body


def _publication_sort_key(sample):
    best = (0, 0, 0)
    for field in ("publication_date", "date"):
        value = sample.get(field)
        if isinstance(value, str) and (match := _ISO_DATE.search(value)):
            year = int(match.group(1))
            month = int(match.group(2)) if match.group(2) and 1 <= int(match.group(2)) <= 12 else 0
            day = int(match.group(3)) if match.group(3) and 1 <= int(match.group(3)) <= 31 else 0
            best = max(best, (year, month, day))
    for field in ("publication_year", "year", "pubYear"):
        value = sample.get(field)
        if isinstance(value, int) and 1800 <= value <= 2100:
            best = max(best, (value, 0, 0))
        elif isinstance(value, str) and (match := _YEAR.search(value)):
            best = max(best, (int(match.group()), 0, 0))
    return best


def _extract_opening_year(first_page):
    header = "\n".join(first_page.splitlines()[:6])
    if match := re.search(r"\(((?:19|20)\d{2})\)", header):
        return int(match.group(1))
    return None


def _timeout_seconds(value):
    if value is None:
        value = os.environ.get("AGENTBRIDGE_PAPER_STYLE_HTTP_TIMEOUT_S", _DEFAULT_TIMEOUT_S)
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        seconds = 0
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Paper style HTTP timeout must be a positive number of seconds")
    return seconds


def _require_public_https_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443)):
        raise _SourceError("The OA source did not provide a public HTTPS URL")


def _connect_public_address(endpoint, timeout, source_address):
    host, port = endpoint
    deadline = time.monotonic() + timeout
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise _SourceError(f"Could not resolve OA host {host}: {exc}") from exc
    if not addresses or any(not ipaddress.ip_address(record[4][0]).is_global for record in addresses):
        raise _SourceError(f"OA host {host} resolved to a non-public address")
    for family, socket_type, protocol, _, address in addresses:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        connection = None
        try:
            connection = socket.socket(family, socket_type, protocol)
            connection.settimeout(remaining)
            if source_address:
                connection.bind(source_address)
            connection.connect(address)
            return connection
        except OSError as exc:
            if connection is not None:
                connection.close()
            last_error = exc
    raise last_error


class _PublicHTTPSConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # HTTPSConnection retains the original host for certificate verification and SNI.
        self._create_connection = _connect_public_address


class _PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        _require_public_https_url(request.full_url)
        return self.do_open(_PublicHTTPSConnection, request, context=self._context)


class _PublicRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_public_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _Reader:
    def __init__(self, timeout, deadline):
        self.timeout = _timeout_seconds(timeout)
        self.deadline = deadline
        self.diagnostics = []
        self._local = build_opener(ProxyHandler({}), _NoRedirects())
        self._remote = build_opener(_PublicRedirects())
        self._public_download = build_opener(ProxyHandler({}), _PublicHTTPSHandler(), _PublicRedirects())

    def diagnostic(self, source, message):
        self.diagnostics.append({"source": source, "message": message})

    def bytes(self, url, params=None, *, local=False, source_url=False):
        active = self.timeout
        if self.deadline is not None:
            active = min(active, self.deadline - time.monotonic())
        if active <= 0:
            raise _SourceError("The workflow round deadline was reached before the request")
        expires = time.monotonic() + active
        if source_url:
            _require_public_https_url(url)
        if params:
            url = f"{url}?{urlencode(params)}"
        request = Request(url, headers={"User-Agent": "AgentBridgeWorkbench/1.0"})
        opener = self._local if local else self._public_download if source_url else self._remote
        try:
            remaining = expires - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            with opener.open(request, timeout=remaining) as response:
                data = bytearray()
                while chunk := response.read1(65536):
                    data.extend(chunk)
                    if len(data) > _MAX_DOWNLOAD_BYTES:
                        raise _SourceError(f"Response exceeded the {_MAX_DOWNLOAD_BYTES // 1024 ** 2} MiB download limit")
                    if time.monotonic() >= expires:
                        raise TimeoutError
                return bytes(data)
        except HTTPError as exc:
            raise _SourceError(f"HTTP {exc.code} {exc.reason}") from exc
        except (URLError, OSError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, TimeoutError):
                raise _SourceError(f"Request timed out after {active:g} s (effective request limit)") from exc
            raise _SourceError(f"Connection failed: {reason}") from exc

    def json(self, url, params=None, *, local=False):
        return json.loads(self.bytes(url, params, local=local))


def _excerpts(parts):
    """Keep a beginning and ending excerpt for long sections, each with its original location."""
    groups = {}
    for heading, page, location, text in parts:
        text = text.strip()
        if text:
            groups.setdefault(heading, []).append((page, location, text))
    excerpts = []
    for heading, entries in groups.items():
        page, location, first = entries[0]
        if len(entries) == 1 and len(first) <= _EXCERPT_CHARS:
            excerpts.append(_excerpt(heading, page, location, first, "none"))
            continue
        page_end, location_end, last = entries[-1]
        excerpt_size = _EXCERPT_CHARS // 2
        if len(entries) == 1 or first != last or page != page_end or location != location_end:
            excerpts.append(_excerpt(heading, page, location, first[:excerpt_size], "start"))
            excerpts.append(_excerpt(heading, page_end, location_end, last[-excerpt_size:], "end"))
        else:
            excerpts.append(_excerpt(heading, page, location, first[:_EXCERPT_CHARS], "start"))
    return excerpts


def _excerpt(heading, page, location, text, excerpt):
    return {"section": heading, "page": page, "location": location, "text": text.strip(), "excerpt": excerpt}


def _sample(source, location, *, title="", doi="", journal="", abstract="", version="unknown", note=""):
    abstract = _clean(abstract)
    return {
        "title": _clean(title), "doi": _doi(doi), "journal": _clean(journal), "source": source,
        "location": location, "version": version if version in _VERSION_RANK else "unknown",
        "coverage": "abstract_only" if abstract else "metadata_only", "coverage_note": note,
        "sections": _excerpts([("Abstract", None, "Abstract metadata", abstract)]) if abstract else [],
    }


def _pdf_document(value):
    try:
        pdf = import_module("pymupdf")
    except ImportError:
        try:
            pypdf = import_module("pypdf")
        except ImportError as exc:
            raise _SourceError("Install PyMuPDF or pypdf in the Workbench Python environment to read PDF text") from exc
        document = pypdf.PdfReader(io.BytesIO(value) if isinstance(value, bytes) else value)
        metadata = document.metadata
        return (metadata.title or "") if metadata else "", [page.extract_text() or "" for page in document.pages]
    document = pdf.open(stream=value, filetype="pdf") if isinstance(value, bytes) else pdf.open(value)
    with document:
        return (document.metadata or {}).get("title", ""), [page.get_text() for page in document]


def _pdf_parts(pages):
    heading = "Opening page"
    parts = []
    for page, text in enumerate(pages, 1):
        lines = []
        location = f"PDF page {page}"
        for line in text.splitlines():
            line = line.strip()
            normalized_line = "Abstract" if line.replace(" ", "").casefold() == "abstract" else line
            match = _HEADINGS.fullmatch(normalized_line) or _ABSTRACT_LINE.match(line)
            if match:
                parts.append((heading, page, location, "\n".join(lines)))
                heading = match.group(1).capitalize() if match.re is _HEADINGS else "Abstract"
                lines = [match.group(1)] if match.re is _ABSTRACT_LINE and match.group(1) else []
            elif match := _CAPTION.match(line):
                parts.append(("Table captions" if match.group(1).lower() == "table" else "Figure captions",
                              page, location, line))
            else:
                lines.append(line)
        parts.append((heading, page, location, "\n".join(lines)))
    return parts


def _read_pdf(sample, value, target_journal):
    try:
        title, pages = _pdf_document(value)
    except Exception as exc:
        if sample["coverage"] != "abstract_only":
            sample["coverage"] = "unreadable"
        sample["coverage_note"] = f"PDF text extraction failed: {exc}"
        return sample
    first_page = pages[0] if pages else ""
    article_dois = list(dict.fromkeys(doi for label in _ARTICLE_DOI_LINE.findall(first_page) if (doi := _doi(label))))
    if sample["version"] == "submittedVersion":
        article_dois = [doi for doi in article_dois if not doi.startswith("10.48550/arxiv.")]
    doi_confirmed = bool(sample["doi"] and sample["doi"] in article_dois)
    if sample["doi"] and article_dois and not doi_confirmed:
        sample["identity_mismatch"] = True
        sample["coverage_note"] = (f"PDF identifies article DOI {', '.join(article_dois)}. "
                                   f"The requested article DOI is {sample['doi']}.")
        return sample
    pdf_title = _clean(title) if (title and title.lower() not in {"untitled", "main"}
                                  and not title.lower().endswith((".pdf", ".docx", ".tex"))) else ""
    if sample["title"] and first_page.strip() and not doi_confirmed:
        title_ok = _title_matches_pdf(sample["title"], pdf_title, first_page)
        journal_ok = bool(sample["journal"]) and _journal_in_text(sample["journal"], first_page)
        if not title_ok and not journal_ok:
            sample["identity_mismatch"] = True
            sample["coverage_note"] = (
                "PDF title and opening-page journal do not match the bibliographic record."
            )
            return sample
    if pdf_title:
        sample["title"] = sample["title"] or pdf_title
    if not sample["doi"] and len(article_dois) == 1:
        sample["doi"] = article_dois[0]
    if not sample["journal"] and _journal_in_text(target_journal, first_page):
        sample["journal"] = target_journal
    if not sample.get("publication_date") and not sample.get("publication_year"):
        if year := _extract_opening_year(first_page):
            sample["publication_year"] = year
    if sample["version"] == "unknown":
        if re.search(r"\b(?:accepted manuscript|journal pre-proof|author manuscript)\b", first_page, re.I):
            sample["version"] = "acceptedVersion"
        elif re.search(r"\barxiv\s*:\s*\S+|\bpreprint (?:submitted|version)\b", first_page, re.I):
            sample["version"] = "submittedVersion"
    parts = _pdf_parts(pages)
    nonempty_pages = sum(bool(text.strip()) for text in pages)
    headings = {heading for heading, _, _, text in parts if text.strip()}
    complete_body = _has_early_and_late_body(headings)
    main_text = sum(len(_clean(text)) for heading, _, _, text in parts
                    if heading not in {"Opening page", "Abstract", "References", "Bibliography", "Acknowledgments",
                                       "Acknowledgements", "Figure captions", "Table captions"})
    sample["page_count"] = len(pages)
    sample["readable_page_count"] = nonempty_pages
    if nonempty_pages == 0:
        if sample["coverage"] != "abstract_only":
            sample["coverage"] = "unreadable"
        sample["coverage_note"] = "PDF has no readable text layer. Supply an OCR PDF or publisher full text."
        return sample
    excerpts = _excerpts(parts)
    if complete_body and main_text >= 600 and nonempty_pages == len(pages) and not _PDF_EXCERPT.search(first_page):
        sample["coverage"] = "full_text"
        sample["coverage_note"] = "All PDF pages yielded text and both early and late article sections were identified."
    elif "Abstract" in headings and headings <= {"Opening page", "Abstract"} and len(pages) == 1:
        sample["coverage"] = "abstract_only"
        sample["coverage_note"] = "Only the abstract and opening material were identified on the single PDF page."
    else:
        sample["coverage"] = "partial_text"
        sample["coverage_note"] = (f"Text recovered on {nonempty_pages}/{len(pages)} PDF pages. "
                                   "Article-body coverage could not be established from the extracted structure.")
    existing_abstract = [section for section in sample["sections"] if section["section"] == "Abstract"]
    sample["sections"] = (existing_abstract if "Abstract" not in headings else []) + excerpts
    return sample


def _same_article(first, second):
    if first["doi"] and second["doi"]:
        return first["doi"] == second["doi"]
    first_journal, second_journal = (_normalized(item["journal"]) for item in (first, second))
    if first_journal and second_journal and first_journal != second_journal:
        return False
    first_title = _normalized(first["title"]).replace(" ", "")
    second_title = _normalized(second["title"]).replace(" ", "")
    return bool(first_title and first_title == second_title) or first["location"] == second["location"]


def _add(samples, sample):
    matches = [item for item in samples if _same_article(item, sample)]
    if len({item["doi"] for item in matches if item["doi"]}) > 1:
        # A title-only observation cannot disambiguate records with different DOIs.
        return
    if not matches:
        samples.append(sample)
        return
    choices = [*matches, sample]
    best = max(choices, key=lambda item: (_COVERAGE_RANK[item["coverage"]], _VERSION_RANK[item["version"]]))
    if any(item.get("benchmark") for item in choices):
        best["benchmark"] = True
    for field in ("title", "doi", "journal"):
        best[field] = best[field] or next((item[field] for item in choices if item[field]), "")
    for field in ("publication_date", "publication_year"):
        if not best.get(field):
            found_value = next((item[field] for item in choices if item.get(field)), None)
            if found_value is not None:
                best[field] = found_value
    index = samples.index(matches[0])
    samples[:] = [item for item in samples if item not in matches]
    samples.insert(index, best)


def _benchmarks(benchmarks, project, target, reader):
    samples = []
    for benchmark in benchmarks:
        if isinstance(benchmark, (str, Path)):
            benchmark = {"doi": str(benchmark)} if _doi(benchmark) and not str(benchmark).lower().endswith(".pdf") else {"path": benchmark}
        if not isinstance(benchmark, dict):
            raise ValueError("A style benchmark must be a PDF path, DOI or object with path/doi fields")
        doi = _doi(benchmark.get("doi"))
        raw_path = benchmark.get("path") or benchmark.get("pdf_path")
        if not raw_path and not doi:
            raise ValueError("A style benchmark requires a PDF path or a valid DOI")
        if raw_path:
            if not isinstance(raw_path, (str, Path)) or "://" in str(raw_path) or str(raw_path).startswith(("\\\\", "//")):
                raise ValueError("A style benchmark PDF must be a local file path")
            path = (project / Path(raw_path).expanduser()).resolve()
            if path.suffix.lower() != ".pdf":
                raise ValueError("A style benchmark file must be a PDF")
            sample = _sample("benchmark_pdf", str(path), doi=doi)
            _read_pdf(sample, path, target)
            if sample["coverage"] == "unreadable" or sample.get("identity_mismatch"):
                reader.diagnostic("benchmark_pdf", f"{path}: {sample['coverage_note']}")
        else:
            sample = _sample("benchmark_doi", f"https://doi.org/{doi}", doi=doi,
                             note="DOI supplied. Readable text has not yet been retrieved.")
        if title := _clean(benchmark.get("title")):
            sample["title_hint"] = title
        if journal := _clean(benchmark.get("journal")):
            sample["journal_hint"] = journal
        sample["benchmark"] = True
        _add(samples, sample)
    return samples


def _matches_target(sample, target):
    return _normalized(sample["journal"]) == _normalized(target)


def _verified_target_full_text(sample, target):
    return (sample["coverage"] == "full_text" and _matches_target(sample, target)
            and sample["version"] != "submittedVersion")


def _target_full_count(samples, target):
    return sum(_verified_target_full_text(sample, target) for sample in samples)


def _can_stop(samples, target, desired):
    return _target_full_count(samples, target) >= desired


def _zotero_sources(reader, target, samples):
    try:
        # The local API returns all matches when limit is omitted. Its quick search does not filter publicationTitle.
        rows = reader.json(f"{_ZOTERO}/items/top", {"itemType": "journalArticle", "sort": "date", "direction": "desc"}, local=True)
    except (ValueError, OSError) as exc:
        reader.diagnostic("zotero", f"Local Zotero API unavailable ({exc}). Open Zotero and enable its local API in Settings → Advanced.")
        return
    if not isinstance(rows, list):
        reader.diagnostic("zotero", "The local API returned an unexpected item list.")
        return
    found = False
    for row in rows:
        item = row.get("data", {})
        key = item.get("key", "")
        if not re.fullmatch(r"[A-Za-z0-9]{8}", key):
            continue
        item_location = f"{_ZOTERO}/items/{key}"
        sample = _sample("zotero", item_location, title=item.get("title"), doi=item.get("DOI"),
                         journal=item.get("publicationTitle"), abstract=item.get("abstractNote"),
                         note="Zotero bibliographic record. No readable PDF attachment was retrieved.")
        sample["publication_date"] = _clean(item.get("date"))
        benchmark = any(reference.get("benchmark") and _same_article(reference, sample) for reference in samples)
        if not benchmark and (not _matches_target(sample, target) or _can_stop(samples, target, _MAX_SAMPLES)):
            continue
        if any(record["coverage"] == "full_text" and _same_article(record, sample) for record in samples):
            _add(samples, sample)
            continue
        found = True
        try:
            children = reader.json(f"{item_location}/children", local=True)
        except (ValueError, OSError) as exc:
            reader.diagnostic("zotero", f"Could not list attachments for {key}: {exc}")
            _add(samples, sample)
            continue
        if not isinstance(children, list):
            reader.diagnostic("zotero", f"The local API returned an unexpected attachment list for {key}.")
            _add(samples, sample)
            continue
        for child_row in children:
            child = child_row.get("data", {})
            attachment = child.get("key", "")
            if (not re.fullmatch(r"[A-Za-z0-9]{8}", attachment)
                    or (child.get("contentType") != "application/pdf"
                        and not child.get("filename", "").lower().endswith(".pdf"))):
                continue
            if any(_SUPPLEMENT_NAME.match(child.get(field) or "") for field in ("title", "filename")):
                continue
            file_location = f"{_ZOTERO}/items/{attachment}/file/view/url"
            try:
                file_url = reader.bytes(file_location, local=True).decode("utf-8").strip()
                uri = urlsplit(file_url)
                if uri.scheme != "file" or uri.netloc not in {"", "localhost"}:
                    raise _SourceError("Zotero did not return a local attachment file URL")
                path = Path(url2pathname(uri.path))
                if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
                    raise _SourceError("Zotero did not return a local attachment path")
                attachment_sample = _read_pdf({**sample, "location": str(path), "zotero_item": key}, path, target)
                if attachment_sample.get("identity_mismatch"):
                    reader.diagnostic("zotero", f"Attachment {attachment}: {attachment_sample['coverage_note']}")
                    continue
                _add(samples, attachment_sample)
                if attachment_sample["coverage"] == "full_text":
                    break
                if attachment_sample["coverage"] == "unreadable":
                    reader.diagnostic("zotero", f"Attachment {attachment}: {attachment_sample['coverage_note']}")
            except (ValueError, OSError) as exc:
                reader.diagnostic("zotero", f"Could not open PDF attachment {attachment}: {exc}")
        _add(samples, sample)
    if not found and not _can_stop(samples, target, _MIN_FULL_TEXTS):
        reader.diagnostic("zotero", f"No matching Zotero journal articles with a PDF to inspect for {target}.")


def _project_pdf_sources(project, target, samples, reader):
    paths = {}
    for directory in (project / "raw" / "refs", project / "refs"):
        directory = directory.resolve()
        if not directory.is_relative_to(project) or not directory.is_dir():
            continue
        for candidate in directory.rglob("*"):
            if candidate.suffix.lower() == ".pdf" and candidate.is_file():
                resolved = candidate.resolve()
                if resolved.is_relative_to(directory):
                    try:
                        paths[resolved] = resolved.stat().st_mtime_ns
                    except OSError as exc:
                        reader.diagnostic("project_pdf", f"Could not inspect {resolved}: {exc}")
    unknown = 0
    for path in sorted(paths, key=lambda path: (-paths[path], path)):
        if _can_stop(samples, target, _MAX_SAMPLES):
            break
        if any(sample["location"] == str(path) for sample in samples):
            continue
        sample = _read_pdf(_sample("project_pdf", str(path)), path, target)
        if _matches_target(sample, target) or any(item.get("benchmark") and _same_article(item, sample) for item in samples):
            _add(samples, sample)
        elif sample["coverage"] == "unreadable":
            reader.diagnostic("project_pdf", f"{path}: {sample['coverage_note']}")
        else:
            unknown += 1
    if not paths:
        reader.diagnostic("project_pdf", "No PDFs were found in project raw/refs/ or refs/.")
    elif unknown:
        reader.diagnostic("project_pdf", f"Skipped {unknown} project PDFs without a verified {target} journal match or explicit benchmark identity.")


def _refs_metadata(project, target, reader, samples):
    output = []
    paths = (directory / name for directory in (project, project / "raw", project / "refs", project / "raw" / "refs")
             for name in ("refs.md", "references.md"))
    for path in paths:
        if not path.is_file() or not path.resolve().is_relative_to(project):
            continue
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as exc:
            reader.diagnostic(path.name, f"{path}: {exc}")
            continue
        output.append({"source": path.name, "location": str(path), "coverage": "metadata_only", "line_count": len(lines)})
        target_words = f" {_normalized(target)} "
        for line_number, line in enumerate(lines, 1):
            doi = _doi(line)
            if not doi or target_words not in f" {_normalized(line)} ":
                continue
            if any(item["doi"] == doi for item in samples):
                continue
            _add(samples, _sample(path.name, f"{path}:{line_number}", doi=doi,
                                  note=f"Bibliographic line in {path.name}. No article text was read from this source."))
    return output


def _openalex_abstract(data):
    return " ".join(word for _, word in sorted((position, word) for word, positions in (data or {}).items()
                                                for position in positions))


def _openalex_params(params):
    api_key = os.environ.get("OPENALEX_API_KEY")
    return {**params, "api_key": api_key} if api_key else params


def _download_pdf(reader, sample, url, target):
    try:
        data = reader.bytes(url, source_url=True)
        if b"%PDF-" not in data[:1024]:
            raise _SourceError("The OA link returned a non-PDF response. Supply a readable PDF or another OA copy.")
    except (ValueError, OSError) as exc:
        reader.diagnostic(sample["source"], f"Could not retrieve OA PDF for {sample['doi'] or sample['title']}: {exc}")
        return sample
    copy = _read_pdf({**sample, "location": url}, data, target)
    if copy.get("identity_mismatch"):
        reader.diagnostic(sample["source"], copy["coverage_note"])
        return sample
    return copy


def _openalex_work(reader, work, target, samples, *, benchmark=False):
    primary = work.get("primary_location") or {}
    source = primary.get("source") or {}
    journal = source.get("display_name", "")
    doi = _doi(work.get("doi"))
    sample = _sample("openalex", work.get("id") or f"https://doi.org/{doi}", title=work.get("title"),
                     doi=doi, journal=journal, abstract=_openalex_abstract(work.get("abstract_inverted_index")),
                     note="OpenAlex record. No readable OA article body was retrieved.")
    if pub_date := _clean(work.get("publication_date")):
        sample["publication_date"] = pub_date
    if isinstance(work.get("publication_year"), int):
        sample["publication_year"] = work["publication_year"]
    if not benchmark and not _matches_target(sample, target):
        return
    best = work.get("best_oa_location") or {}
    seen = set()
    for location in [best, *(work.get("locations") or [])]:
        pdf = location.get("pdf_url")
        if not pdf or not location.get("is_oa") or pdf in seen:
            continue
        seen.add(pdf)
        version = location.get("version") or "unknown"
        if any(item["coverage"] == "full_text" and _VERSION_RANK[item["version"]] >= _VERSION_RANK.get(version, 1)
               and _same_article(sample, item) for item in samples):
            continue
        copy = _download_pdf(reader, {**sample, "version": version if version in _VERSION_RANK else "unknown"}, pdf, target)
        _add(samples, copy)
        if copy["coverage"] == "full_text" and copy["version"] != "submittedVersion":
            break
    _add(samples, sample)


def _openalex_sources(reader, target, terms, samples):
    try:
        payload = reader.json(f"{_OPENALEX}/sources", _openalex_params({"search": target, "per_page": _SEARCH_RESULTS}))
        journals = [source for source in payload.get("results", [])
                    if source.get("type") == "journal" and _normalized(source.get("display_name")) == _normalized(target)]
        source_ids = [source["id"].rsplit("/", 1)[-1] for source in journals if source.get("id")]
        if not source_ids:
            reader.diagnostic("openalex", f"No exact OpenAlex journal title matched {target}.")
            return
        filters = f"primary_location.source.id:{'|'.join(source_ids)},open_access.is_oa:true,type:article"
        params = {"filter": filters, "per_page": _SEARCH_RESULTS}
        if terms:
            params["search"] = terms
        else:
            params["sort"] = "publication_date:desc"
        payload = reader.json(f"{_OPENALEX}/works", _openalex_params(params))
        for work in payload.get("results", []):
            _openalex_work(reader, work, target, samples)
            if _can_stop(samples, target, _MAX_SAMPLES):
                break
        if not payload.get("results"):
            reader.diagnostic("openalex", f"No OA research articles found in {target} for the search terms.")
    except (ValueError, OSError) as exc:
        reader.diagnostic("openalex", f"Could not search OpenAlex: {exc}. For authenticated access configure OPENALEX_API_KEY.")


def _xml_text(element):
    return _clean(" ".join(element.itertext())) if element is not None else ""


def _jats_parts(article):
    parts = []
    for abstract in article.findall("./front/article-meta/abstract"):
        parts.append(("Abstract", None, "JATS front/article-meta/abstract", _xml_text(abstract)))

    def add_section(element, path, heading):
        paragraphs = [_xml_text(paragraph) for paragraph in element.findall("p")]
        if paragraphs:
            parts.append((heading, None, path, "\n".join(paragraphs)))
        for index, section in enumerate(element.findall("sec"), 1):
            name = _xml_text(section.find("title")) or section.get("sec-type") or f"Section {index}"
            identifier = section.get("id") or f"sec[{index}]"
            add_section(section, f"{path}/{identifier}", name)

    body = article.find("body")
    if body is not None:
        add_section(body, "JATS body", "Article body")
        for tag, heading in (("fig", "Figure captions"), ("table-wrap", "Table captions")):
            for index, wrapper in enumerate(body.iter(tag), 1):
                caption = wrapper.find("caption")
                if caption is not None:
                    parts.append((heading, None, f"JATS body/{wrapper.get('id') or f'{tag}[{index}]'}", _xml_text(caption)))
    return parts


def _pmc_work(reader, work, target, samples, *, benchmark=False):
    journal = work.get("journalTitle") or ((work.get("journalInfo") or {}).get("journal") or {}).get("title")
    pmcid = work.get("pmcid") or ""
    doi = _doi(work.get("doi"))
    location = f"https://europepmc.org/articles/{pmcid}" if pmcid else f"https://doi.org/{doi}"
    sample = _sample("europe_pmc", location, title=work.get("title"), doi=doi, journal=journal,
                     abstract=work.get("abstractText"), note="Europe PMC record. No readable OA article body was retrieved.")
    if pub_date := _clean(work.get("firstPublicationDate")):
        sample["publication_date"] = pub_date
    if pub_year := _clean(work.get("pubYear")):
        if pub_year.isdigit():
            sample["publication_year"] = int(pub_year)
    if not benchmark and not _matches_target(sample, target):
        return
    if any(item["coverage"] == "full_text" and item["version"] != "submittedVersion" and _same_article(sample, item) for item in samples):
        return
    if re.fullmatch(r"PMC\d+", pmcid) and work.get("isOpenAccess") == "Y":
        try:
            url = f"{_PMC}/{pmcid}/fullTextXML"
            root = ET.fromstring(reader.bytes(url))
            article = root if root.tag == "article" else root.find(".//article")
            if article is None:
                raise _SourceError("The OA XML response did not contain an article")
            parts = _jats_parts(article)
            body_parts = [(heading, text) for heading, _, path, text in parts if path.startswith("JATS body")
                          and heading not in {"Figure captions", "Table captions"} and text.strip()]
            if body_parts:
                body_chars = sum(len(_clean(text)) for _, text in body_parts)
                complete_body = _has_early_and_late_body(heading for heading, _ in body_parts)
                sample["coverage"] = "full_text" if complete_body and body_chars >= 600 else "partial_text"
                sample["coverage_note"] = (
                    "Article body retrieved from Europe PMC OA fullTextXML."
                    if sample["coverage"] == "full_text"
                    else "OA XML contained only partial article body sections."
                )
                sample["location"] = url
                if article.find("./front/article-meta/article-id[@pub-id-type='manuscript']") is not None:
                    sample["version"] = "acceptedVersion"
            elif any(heading == "Abstract" and text for heading, _, _, text in parts):
                sample["coverage"] = "abstract_only"
                sample["coverage_note"] = "The OA XML contained an abstract without article body text."
                sample["location"] = url
            if parts:
                existing_abstract = sample["sections"] if not any(heading == "Abstract" for heading, _, _, _ in parts) else []
                sample["sections"] = existing_abstract + _excerpts(parts)
        except (ValueError, OSError, ET.ParseError) as exc:
            reader.diagnostic("europe_pmc", f"Could not read OA XML for {pmcid}: {exc}")
    _add(samples, sample)


def _pmc_sources(reader, target, terms, samples, *, doi=None):
    query = f'DOI:"{doi}"' if doi else f'JOURNAL:"{target.replace(chr(34), " ")}" AND OPEN_ACCESS:y'
    if terms and not doi:
        query += f' AND TITLE_ABS:"{terms.replace(chr(34), " ")}"'
    try:
        payload = reader.json(f"{_PMC}/search", {"query": query, "format": "json", "resultType": "core", "pageSize": _SEARCH_RESULTS})
        for work in payload.get("resultList", {}).get("result", []):
            _pmc_work(reader, work, target, samples, benchmark=bool(doi))
            if not doi and _can_stop(samples, target, _MAX_SAMPLES):
                break
        if not payload.get("resultList", {}).get("result", []) and not doi:
            reader.diagnostic("europe_pmc", f"No OA Europe PMC records matched {target} and the search terms.")
    except (ValueError, OSError) as exc:
        reader.diagnostic("europe_pmc", f"Could not search Europe PMC: {exc}")


def _arxiv_sources(reader, target, terms, samples):
    journal = target.replace('"', ' ')
    query = f'jr:"{journal}"'
    if terms:
        query += f' AND all:"{terms.replace(chr(34), " ")}"'
    try:
        root = ET.fromstring(reader.bytes(_ARXIV, {"search_query": query, "max_results": _SEARCH_RESULTS}))
        entries = root.findall(f"{_ATOM}entry")
        for entry in entries:
            journal_ref = entry.findtext(f"{_ARXIV_NS}journal_ref", "")
            if not _journal_in_text(target, journal_ref):
                continue
            arxiv_url = entry.findtext(f"{_ATOM}id", "")
            arxiv_id = urlsplit(arxiv_url).path.removeprefix("/abs/")
            if not re.fullmatch(r"(?:\d{4}\.\d{4,5}|[A-Za-z][A-Za-z.-]*/\d{7})(?:v\d+)?", arxiv_id):
                continue
            sample = _sample("arxiv", f"https://arxiv.org/abs/{arxiv_id}", title=entry.findtext(f"{_ATOM}title"),
                             doi=entry.findtext(f"{_ARXIV_NS}doi"), journal=target,
                             abstract=entry.findtext(f"{_ATOM}summary"), version="submittedVersion",
                             note="arXiv preprint linked to the target journal. The journal version was not retrieved from arXiv.")
            if published := _clean(entry.findtext(f"{_ATOM}published", "")):
                sample["publication_date"] = published[:10]
            if any(item["coverage"] == "full_text" and _same_article(sample, item) for item in samples):
                continue
            _add(samples, _download_pdf(reader, sample, f"https://arxiv.org/pdf/{arxiv_id}", target))
            if sum(item["coverage"] == "full_text" for item in samples) >= _MAX_SAMPLES:
                break
        if not entries:
            reader.diagnostic("arxiv", f"No arXiv records with journal reference {target} and the search terms.")
    except (ValueError, OSError, ET.ParseError) as exc:
        reader.diagnostic("arxiv", f"Could not search arXiv: {exc}")


def _resolve_benchmark_dois(reader, target, samples):
    for sample in list(samples):
        doi = sample["doi"]
        if not sample.get("benchmark") or not doi or sample["coverage"] == "full_text":
            continue
        try:
            work = reader.json(f"{_OPENALEX}/works/https://doi.org/{quote(doi, safe='/')}", _openalex_params({}))
            if _doi(work.get("doi")) == doi:
                _openalex_work(reader, work, target, samples, benchmark=True)
        except (ValueError, OSError) as exc:
            reader.diagnostic("openalex", f"Could not resolve benchmark DOI {doi}: {exc}. For authenticated access configure OPENALEX_API_KEY.")
        if not any(item["doi"] == doi and item["coverage"] == "full_text" for item in samples):
            _pmc_sources(reader, target, "", samples, doi=doi)


def _select_samples(samples, target):
    def rank(sample):
        return (bool(sample.get("benchmark")), sample["coverage"] == "full_text",
                _matches_target(sample, target) and sample["version"] != "submittedVersion",
                _COVERAGE_RANK[sample["coverage"]], _publication_sort_key(sample))

    ordered = sorted(samples, key=rank, reverse=True)
    minimum = [sample for sample in ordered if _verified_target_full_text(sample, target)][:_MIN_FULL_TEXTS]
    remaining = [sample for sample in ordered if sample not in minimum][:_MAX_SAMPLES - len(minimum)]
    return [sample for sample in ordered if sample in minimum or sample in remaining]


def _json_size(value):
    return len(json.dumps(value, ensure_ascii=True))


def _shorten(value, limit):
    if _json_size(value) <= limit:
        return value
    low, high = 0, min(len(value), limit)
    while low < high:
        middle = (low + high + 1) // 2
        if _json_size(value[:middle] + "...") > limit:
            high = middle - 1
        else:
            low = middle
    return value[:low] + "..."


def _bound_fields(record, limits):
    changed = False
    for field, limit in limits.items():
        value = record.get(field)
        if isinstance(value, str):
            record[field] = _shorten(value, limit)
            changed |= record[field] != value
    if changed:
        record["metadata_shortened"] = True


def _section_priority(section):
    name = _normalized(section["section"])
    if name in {"opening page", "references", "bibliography", "acknowledgments", "acknowledgements"}:
        return 2
    if section["excerpt"] == "end":
        return 1
    return 0


def _bound_transport(receipt):
    """Bound the serialized result, reserving context for the manuscript and its evidence."""
    _bound_fields(receipt, {"target_journal": 320})
    for item in receipt["metadata_sources"]:
        _bound_fields(item, {"location": 480})
    receipt["coverage_gap"] = [_shorten(gap, 580) for gap in receipt["coverage_gap"]]
    diagnostics = receipt["diagnostics"]
    receipt["diagnostics"] = []
    for entry in diagnostics[:10]:
        _bound_fields(entry, {"message": 300})
        receipt["diagnostics"].append(entry)
    budget = {"max_serialized_chars": _TRANSPORT_CHARS, "sections_omitted": 0,
              "diagnostics_omitted": len(diagnostics) - len(receipt["diagnostics"])}
    receipt["transport_budget"] = budget
    section_lists = []
    for sample in receipt["samples"]:
        _bound_fields(sample, {"title": 320, "title_hint": 320, "journal": 320, "journal_hint": 320, "doi": 320, "location": 640,
                               "coverage_note": 320, "publication_date": 120})
        section_lists.append(sorted(enumerate(sample["sections"]), key=lambda item: _section_priority(item[1])))
        sample["sections"] = []
        sample["excerpts_omitted"] = 0
    # Round-robin across articles so a long sample cannot consume the entire context.
    remaining = _TRANSPORT_CHARS - _json_size(receipt) - 256
    kept = [[] for _ in section_lists]
    for index in range(max(map(len, section_lists), default=0)):
        for sample_index, items in enumerate(section_lists):
            if index >= len(items):
                continue
            original_index, section = items[index]
            _bound_fields(section, {"section": 180, "location": 320})
            size = _json_size(section) + 2
            if size <= remaining:
                kept[sample_index].append((original_index, section))
                remaining -= size
    for sample, items, selected in zip(receipt["samples"], section_lists, kept):
        sample["sections"] = [section for _, section in sorted(selected)]
        sample["excerpts_omitted"] = len(items) - len(selected)
        budget["sections_omitted"] += sample["excerpts_omitted"]
    return receipt


def collect_paper_style_sources(project_dir, target_journal, *, benchmarks=(), search_terms="", timeout=None, deadline=None):
    """Collect up to five samples. ``deadline`` is an optional monotonic workflow deadline.

    ``full_text`` describes the inspected source. The returned sections contain
    located excerpts, with explicit start/end markers wherever a section was shortened.
    """
    target = _clean(target_journal)
    if not _normalized(target):
        raise ValueError("A target journal is required to collect style samples")
    project = Path(project_dir).resolve(strict=True)
    if not project.is_dir():
        raise ValueError("Paper style samples require an existing project directory")
    if isinstance(benchmarks, (str, Path, dict)):
        benchmarks = [benchmarks]
    terms = _clean(search_terms)
    reader = _Reader(timeout, deadline)
    samples = _benchmarks(benchmarks, project, target, reader)
    _zotero_sources(reader, target, samples)
    _project_pdf_sources(project, target, samples, reader)
    _resolve_benchmark_dois(reader, target, samples)
    if not _can_stop(samples, target, _MIN_FULL_TEXTS):
        _openalex_sources(reader, target, terms, samples)
    if not _can_stop(samples, target, _MIN_FULL_TEXTS):
        _pmc_sources(reader, target, terms, samples)
    if not _can_stop(samples, target, _MIN_FULL_TEXTS):
        _arxiv_sources(reader, target, terms, samples)
    metadata_sources = _refs_metadata(project, target, reader, samples)
    selected = _select_samples(samples, target)
    coverage_counts = dict(Counter(sample["coverage"] for sample in selected))
    full_text_count = coverage_counts.get("full_text", 0)
    target_full = _target_full_count(selected, target)
    coverage_gap = []
    if target_full < _MIN_FULL_TEXTS:
        coverage_gap.append(f"{target_full}/{_MIN_FULL_TEXTS} full texts verified for {target}. Supply readable target-journal PDFs or article DOIs with OA full text.")
    omitted_benchmarks = [f"{item['doi'] or item['location']} ({item['coverage']})"
                          for item in samples if item.get("benchmark") and item not in selected]
    if omitted_benchmarks:
        coverage_gap.append(f"Explicit benchmark clues outside the {_MAX_SAMPLES} analysis samples: "
                            + ", ".join(omitted_benchmarks))
    for sample in selected:
        sample["journal_match"] = _matches_target(sample, target)
        if sample["coverage"] != "full_text" or not sample["journal_match"] or sample["version"] == "submittedVersion":
            coverage_gap.append(f"{sample['title'] or sample['doi'] or sample['location']}: "
                                f"{sample['coverage']}, version {sample['version']}, target journal match {sample['journal_match']}. "
                                f"{sample['coverage_note']}")
    return _bound_transport({
        "target_journal": target, "samples": selected, "full_text_count": full_text_count,
        "target_journal_full_text_count": target_full, "coverage_counts": coverage_counts, "coverage_gap": coverage_gap,
        "metadata_sources": metadata_sources, "diagnostics": reader.diagnostics,
        "local_source_order": {"zotero": "publication date, newest first",
                               "project_pdf": "file modification time, newest first (proxy when publication dates are unavailable)"},
        "collection_limits": {"max_samples": _MAX_SAMPLES, "max_search_results_per_query": _SEARCH_RESULTS,
                              "max_chars_per_section": _EXCERPT_CHARS, "request_timeout_s": reader.timeout},
    })
