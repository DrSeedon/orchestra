"""Publish guard (V-1014 / Stage 1B): 2-layer forbidden dictionary for public repos.

Layer 1 (`data/secrets/forbidden-strings.txt`, override `ORCHESTRA_FORBIDDEN_STRINGS`):
real secrets, PII and credentials checked on both public repos and private backups.

Layer 2 (`data/secrets/public-forbidden-strings.txt`, override
`ORCHESTRA_PUBLIC_FORBIDDEN_STRINGS`, plus `$ORCHESTRA_OVERLAY_DIR/security/public-forbidden-strings.txt`
and word-bounded auto-derived identifiers from `$ORCHESTRA_OVERLAY_DIR/projects.yaml`
and `data/provider_accounts.json`): private brand/project names enforced on public
publications. Merge and hook callers scope this layer by repository identity.

Matches are reported by rule label/line number only — values are never printed.
Stdlib only: `scripts/secret_scan.py` imports this module in git hooks.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from app import publication_secrets

ENV_VAR = "ORCHESTRA_FORBIDDEN_STRINGS"
REL_PATH = Path("data/secrets/forbidden-strings.txt")
PUBLIC_ENV_VAR = "ORCHESTRA_PUBLIC_FORBIDDEN_STRINGS"
PUBLIC_REL_PATH = Path("data/secrets/public-forbidden-strings.txt")
OVERLAY_ENV_VAR = "ORCHESTRA_OVERLAY_DIR"
OVERLAY_PUBLIC_REL_PATH = Path("security/public-forbidden-strings.txt")
AUTO_DERIVED_MIN_LEN = 5

AUTO_DERIVED_ALLOWLIST: frozenset[str] = frozenset({
    "orchestra", "default", "claude", "codex", "gemini", "grok",
    "local", "media", "studio", "projects", "project", "server",
    "client", "worker", "workers", "admin", "backup", "backups",
    "global", "public", "private", "overlay", "scripts", "tests",
    "shared", "alpha", "example", "staging", "production", "development",
    "testing", "config", "system", "service", "services", "platform",
    "primary", "secondary", "personal", "account", "accounts", "profile",
    "profiles", "model", "models", "relay", "proxy", "oauth", "tasks",
    "archive", "notes", "docs", "tools", "home", "root", "main", "master",
    "branch", "workspace", "sandbox", "template", "sample", "antigravity",
    "anthropic", "openai", "google", "github", "telegram", "linux",
    "python", "ubuntu", "docker", "sqlite", "postgres", "redis", "nginx",
    "systemd", "generic", "internal", "external", "common", "general",
    "custom", "operator", "owner", "agent", "agents", "assistant",
    "manager", "runner", "daemon", "monitor", "watch", "alerts", "reports",
    "metrics", "status", "state", "queue", "inbox", "outbox", "memory",
    "cache", "store", "index", "search", "files", "assets", "static",
    "build", "deploy", "release", "version", "legacy", "current", "active",
    "archived", "unknown", "unnamed", "other", "misc", "extra", "utils",
    "helper", "helpers", "core", "base", "data", "logs", "temp", "tmp",
    "family", "mobile", "desktop", "laptop", "crypto", "trading", "parsing",
    "webview", "tactics", "ноутбук", "старый", "новый", "сервер", "проект",
    "приложение", "сайт", "данные",
})

# Per Git blob, including intermediate layers and metadata. Never extract to disk.
ARCHIVE_MAX_BYTES = 16 * 1024 * 1024
ARCHIVE_MAX_INPUT_BYTES = 16 * 1024 * 1024
ARCHIVE_MAX_MEMBERS = 1000
ARCHIVE_MAX_DEPTH = 4
_CHUNK = 64 * 1024


class _ArchiveError(Exception):
    """Only fixed, non-secret reasons belong in this exception."""


class _ArchiveBudget:
    def __init__(self):
        self.remaining = ARCHIVE_MAX_BYTES
        self.members = 0

    def consume(self, size: int) -> None:
        self.remaining -= size
        if self.remaining < 0:
            raise _ArchiveError("decompressed byte limit exceeded")

    def member(self) -> None:
        self.members += 1
        if self.members > ARCHIVE_MAX_MEMBERS:
            raise _ArchiveError("archive member limit exceeded")

    def read(self, stream) -> bytes:
        result = bytearray()
        while chunk := stream.read(min(_CHUNK, self.remaining + 1)):
            self.consume(len(chunk))
            result.extend(chunk)
        return bytes(result)


def _archive_kind(data: bytes) -> str | None:
    if data.startswith(b"\x1f\x8b"):
        return "gzip"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return "zip"
    if data.startswith(b"BZh"):
        return "bzip2"
    if data.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if data[257:263] in (b"ustar\x00", b"ustar "):
        return "tar"
    # Old-format tar has no magic; recognize a valid header checksum or empty tar.
    if len(data) >= 512:
        import tarfile

        if len(data) >= 1024 and data[:1024] == bytes(1024):
            return "tar"
        try:
            tarfile.TarInfo.frombuf(data[:512], "utf-8", "surrogateescape")
            return "tar"
        except tarfile.HeaderError:
            pass
    return None


def _inflate(data: bytes, kind: str, budget: _ArchiveBudget, *, concatenated: bool = True,
             metadata=None) -> bytes:
    import bz2
    import lzma
    import zlib

    if not data:
        raise _ArchiveError("corrupt or truncated compressed stream")
    result = bytearray()
    while data:
        budget.member()  # Concatenated streams share the same budget.
        if kind == "gzip" and metadata is not None:
            if len(data) < 10:
                raise _ArchiveError("corrupt gzip header")
            offset, flags = 10, data[3]
            if flags & 4:  # FEXTRA
                if offset + 2 > len(data):
                    raise _ArchiveError("corrupt gzip header")
                offset += 2 + int.from_bytes(data[offset:offset + 2], "little")
            for flag in (8, 16):  # FNAME, FCOMMENT
                if flags & flag:
                    end = data.find(b"\0", offset)
                    if end < 0:
                        raise _ArchiveError("corrupt gzip header")
                    offset = end + 1
            if offset > len(data):
                raise _ArchiveError("corrupt gzip header")
            budget.consume(offset - 10)
            metadata(data[10:offset])
        if kind in ("gzip", "deflate"):
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if kind == "gzip" else -zlib.MAX_WBITS)
        elif kind == "bzip2":
            decoder = bz2.BZ2Decompressor()
        else:
            decoder = lzma.LZMADecompressor(memlimit=32 * 1024 * 1024)
        pending = data
        while True:
            chunk = decoder.decompress(pending, min(_CHUNK, budget.remaining + 1))
            budget.consume(len(chunk))
            result.extend(chunk)
            if decoder.eof:
                data = decoder.unused_data
                break
            pending = decoder.unconsumed_tail if kind in ("gzip", "deflate") else b""
            if not pending and (not chunk if kind in ("gzip", "deflate") else decoder.needs_input):
                raise _ArchiveError("corrupt or truncated compressed stream")
        if not concatenated and data:
            raise _ArchiveError("corrupt zip compressed stream")
        if kind in ("gzip", "xz"):
            padding = len(data) - len(data.lstrip(b"\0"))
            if kind == "xz" and padding % 4:
                raise _ArchiveError("corrupt xz padding")
            data = data[padding:]
    return bytes(result)


def _zip_payload(payload: bytes, archive, member, budget: _ArchiveBudget) -> bytes:
    import struct
    import zipfile
    import zlib

    # ZipFile validates local names, unsupported flags and overlapping spans, but
    # ZipExtFile's BZIP2 path decompresses without max_length. Its size field can
    # also truncate output silently. Decode ourselves with a bounded decoder.
    with archive.open(member):
        pass
    flags, method = struct.unpack_from("<HH", payload, member.header_offset + 6)
    if flags != member.flag_bits or method != member.compress_type:
        raise _ArchiveError("corrupt zip local header")
    name, extra = struct.unpack_from("<HH", payload, member.header_offset + 26)
    start = member.header_offset + 30 + name + extra
    raw = payload[start:start + member.compress_size]
    if len(raw) != member.compress_size:
        raise _ArchiveError("truncated zip member")
    if method == zipfile.ZIP_STORED:
        budget.consume(len(raw))
        result = raw
    else:
        result = _inflate(raw, "deflate" if method == zipfile.ZIP_DEFLATED else "bzip2",
                          budget, concatenated=False)
    if len(result) != member.file_size or zlib.crc32(result) != member.CRC:
        raise _ArchiveError("corrupt zip member size or checksum")
    return result


def _check_zip_directory(data: bytes, budget: _ArchiveBudget) -> None:
    """Bound central-directory allocations BEFORE ZipFile constructs ZipInfo objects."""
    import struct

    end = data.rfind(b"PK\x05\x06", max(0, len(data) - 65557))
    if end < 0 or end + 22 > len(data):
        raise _ArchiveError("corrupt zip directory")
    _, disk, start_disk, local_count, count, size, _, comment = struct.unpack_from("<4s4H2LH", data, end)
    if disk or start_disk or local_count != count or count == 65535 or size == 0xffffffff:
        raise _ArchiveError("unsupported multi-disk or ZIP64 directory")
    if end + 22 + comment != len(data) or size > end:
        raise _ArchiveError("corrupt zip directory")
    offset, seen = end - size, 0
    while offset < end:
        if data[offset:offset + 4] != b"PK\x01\x02" or offset + 46 > end:
            raise _ArchiveError("corrupt zip directory")
        budget.member()
        seen += 1
        name, extra, comment = struct.unpack_from("<3H", data, offset + 28)
        offset += 46 + name + extra + comment
    if offset != end or seen != count:
        raise _ArchiveError("corrupt zip directory")


def scan_archive(data: bytes, path: str, rules: list[tuple[str, str]], *,
                 scan_extra=None) -> list[str]:
    """Scan content-detected archives, recursively, with one budget per Git blob."""
    import io
    import tarfile
    import zipfile

    budget = _ArchiveBudget()
    found: list[str] = []

    def text(data: bytes, origin: str) -> None:
        decoded = data.decode("utf-8", "replace")
        found.extend(publication_secrets.archive_findings(decoded, origin, rules))
        if scan_extra is not None:
            found.extend(scan_extra(decoded, origin))

    def visit(payload: bytes, origin: str, depth: int) -> None:
        kind = _archive_kind(payload)
        if kind is None:
            text(payload, origin)
            return
        inner = origin
        try:
            if depth >= ARCHIVE_MAX_DEPTH:
                raise _ArchiveError("archive nesting depth limit exceeded")
            if len(payload) > ARCHIVE_MAX_INPUT_BYTES:
                raise _ArchiveError("archive input byte limit exceeded")
            if kind in ("gzip", "bzip2", "xz"):
                inner = f"{origin}!<{kind}>"
                decoded = _inflate(payload, kind, budget, metadata=lambda value: text(value, inner + " (metadata)"))
                visit(decoded, inner, depth + 1)
            elif kind == "zip":
                _check_zip_directory(payload, budget)
                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    text(archive.comment, origin + "!<comment>")
                    for member in archive.infolist():
                        inner = f"{origin}!{member.filename}"
                        text(member.filename.encode("utf-8"), inner + " (path)")
                        text(member.comment + member.extra, inner + " (metadata)")
                        if member.flag_bits & 1:
                            raise _ArchiveError("encrypted zip member")
                        # ZIP_LZMA has no dictionary-memory limit in ZipExtFile.
                        if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2):
                            raise _ArchiveError("unsupported zip compression method")
                        if member.file_size > budget.remaining:
                            raise _ArchiveError("decompressed byte limit exceeded")
                        visit(_zip_payload(payload, archive, member, budget), inner, depth + 1)
            else:
                if len(payload) % 512 or payload[-1024:] != bytes(1024):
                    raise _ArchiveError("corrupt or truncated tar archive")

                class BoundedTarInfo(tarfile.TarInfo):
                    @classmethod
                    def fromtarfile(cls, archive):
                        return cls._fromtarfile(archive)

                    @classmethod
                    def _fromtarfile(cls, archive, *, dircheck=True):
                        # Extension headers recurse through this entry point on
                        # both older Python and security-patched tarfile builds.
                        buf = archive.fileobj.read(512)
                        try:
                            item = cls.frombuf(buf, archive.encoding, archive.errors)
                        except (tarfile.EOFHeaderError, tarfile.EmptyHeaderError):
                            raise
                        except tarfile.HeaderError:
                            raise _ArchiveError("corrupt tar header") from None
                        budget.member()  # Includes PAX and GNU extension headers.
                        if item.size < 0:
                            raise _ArchiveError("invalid tar member size")
                        if item.type in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.GNUTYPE_LONGNAME,
                                         tarfile.GNUTYPE_LONGLINK) and item.size > _CHUNK:
                            raise _ArchiveError("tar metadata byte limit exceeded")
                        item.offset = archive.fileobj.tell() - 512
                        return item._proc_member(archive)

                with tarfile.open(fileobj=io.BytesIO(payload), mode="r:", tarinfo=BoundedTarInfo,
                                  ignore_zeros=True) as archive:
                    for member in archive:
                        inner = f"{origin}!{member.name}"
                        metadata = "\n".join((member.name, member.linkname, member.uname, member.gname,
                                              *member.pax_headers.keys(), *member.pax_headers.values()))
                        encoded = metadata.encode("utf-8", "replace")
                        # Global PAX metadata is copied onto later members.
                        # Charge each copy before retaining more TarInfo objects.
                        budget.consume(len(encoded))
                        text(encoded, inner + " (metadata)")
                        if member.isreg() or member.type not in tarfile.SUPPORTED_TYPES:
                            if member.size > budget.remaining:
                                raise _ArchiveError("decompressed byte limit exceeded")
                            with archive.extractfile(member) as stream:
                                visit(budget.read(stream), inner, depth + 1)
        except Exception as error:
            # Library exceptions can quote member names or secret payload. Never echo them.
            reason = str(error) if isinstance(error, _ArchiveError) else "corrupt or unreadable archive"
            found.append(publication_secrets.archive_safe_text(f"{inner}: {reason}", rules))

    if _archive_kind(data) is not None:
        visit(data, path, 0)
    return found


def _scan_archive_blob(repo: str | Path, revision: str, path: str, rules: list[tuple[str, str]]) -> list[str]:
    """Inspect a small prefix first; read archive bytes with a fixed input bound."""
    with subprocess.Popen(["git", "-C", str(repo), "cat-file", "blob", f"{revision}:{path}"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            prefix = process.stdout.read(1024)
            if _archive_kind(prefix) is None:
                return []
            data = prefix + process.stdout.read(max(0, ARCHIVE_MAX_INPUT_BYTES + 1 - len(prefix)))
            if len(data) > ARCHIVE_MAX_INPUT_BYTES:
                return [publication_secrets.archive_safe_text(f"{path}: archive input byte limit exceeded", rules)]
            if process.wait() != 0:
                raise RuntimeError("publish guard: git cat-file failed")
            return scan_archive(data, path, rules)
        finally:
            # A plain or oversized blob may still be writing to the pipe.
            if process.poll() is None:
                process.kill()


class _RulePath(Path):
    """Keep the caller's repo through the existing load_rules(list_path(repo)) API.

    An explicit list override can live anywhere, so its parent cannot identify the
    project. Per-value context avoids global state and cross-project races.
    """
    def __init__(
        self,
        *args,
        repo: str | Path | None = None,
        explicit: bool = False,
        is_overlay_public: bool = False,
    ):
        super().__init__(*args)
        self.repo = Path(repo).resolve() if repo is not None else None
        self.explicit = explicit
        self.is_overlay_public = is_overlay_public
        self.from_list_path = True


def _repo_common_parent(repo: str | Path | None, *, platform: bool = False) -> Path | None:
    if repo is None:
        return None
    # Git exports repository-local variables to hooks. They belong to the
    # scanned repository and would override -C when looking up the scanner.
    env = None
    if platform:
        env = os.environ.copy()
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
            env.pop(key, None)
    common = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True, env=env,
    )
    directory = common.stdout.removesuffix("\n")
    if common.returncode == 0 and directory:
        return Path(directory).resolve(strict=True).parent
    return None


def is_public_repository(repo: str | Path) -> bool:
    """Only the core Git repository and explicitly marked repositories use Layer 2.

    Compare main checkouts, never ancestors or fallback dictionary paths.
    The scanner itself may run from a linked checkout.
    """
    main = _repo_common_parent(repo)
    if main is None:
        raise RuntimeError("publish guard: cannot determine repository identity")
    platform = publication_secrets.PLATFORM_ROOT.resolve()
    try:
        (platform / ".git").lstat()
    except FileNotFoundError:
        # A standalone source bundle has no linked checkouts. Never let
        # Git discover an unrelated repository above the bundle.
        core = platform
    else:
        core = _repo_common_parent(platform, platform=True)
        if core is None:
            raise RuntimeError("publish guard: cannot determine core repository identity")
    marker = main / PUBLIC_REL_PATH
    try:
        marker.lstat()
    except FileNotFoundError:
        return main == core
    if not marker.is_file():
        raise RuntimeError("publish guard: invalid public dictionary marker")
    return True


def _overlay_forbidden_path() -> Path | None:
    """Stdlib-only lookup for `$ORCHESTRA_OVERLAY_DIR/security/public-forbidden-strings.txt`."""
    raw_dir = os.environ.get("ORCHESTRA_OVERLAY_DIR", "").strip()
    if not raw_dir or "\x00" in raw_dir or ".." in Path(raw_dir).parts:
        return None
    try:
        root = Path(raw_dir).resolve()
        if not root.is_dir():
            return None
        candidate = (root / "security" / "public-forbidden-strings.txt").resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return None
        return candidate
    except OSError:
        return None


def list_path(repo: str | Path | None = None) -> Path:
    """Explicit env override, else `data/secrets/` of the main checkout of `repo`
    (worktrees have no `data/`) or this installation, else overlay security list fallback."""
    override = os.environ.get(ENV_VAR)
    if override:
        path = _RulePath(override, repo=repo)
        path.explicit = True
        return path
    candidates = []
    parent = _repo_common_parent(repo)
    if parent is not None:
        candidates.append(parent / REL_PATH)
    candidates.append(publication_secrets.PLATFORM_ROOT / REL_PATH)
    existing = next((c for c in candidates if c.is_file()), None)
    if existing is not None:
        return _RulePath(existing, repo=repo)
    overlay_path = _overlay_forbidden_path()
    if overlay_path is not None:
        return _RulePath(overlay_path, repo=repo, is_overlay_public=True)
    return _RulePath(candidates[-1], repo=repo)


def public_list_path(repo: str | Path | None = None) -> Path:
    """Explicit public stop-list override, else `data/secrets/public-forbidden-strings.txt`."""
    override = os.environ.get(PUBLIC_ENV_VAR)
    if override:
        return _RulePath(override, repo=repo, explicit=True)
    candidates = []
    parent = _repo_common_parent(repo)
    if parent is not None:
        candidates.append(parent / PUBLIC_REL_PATH)
    candidates.append(publication_secrets.PLATFORM_ROOT / PUBLIC_REL_PATH)
    return _RulePath(next((c for c in candidates if c.is_file()), candidates[-1]), repo=repo)


def _parse_rule_file(
    path: Path,
    *,
    label_prefix: str = "forbidden-string",
    required: bool = False,
) -> list[tuple[str, str]]:
    """Parse a dictionary file. Fail closed when explicitly configured and missing/empty."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        if required:
            raise RuntimeError(f"publish guard: configured dictionary file not found: {path}") from exc
        return []
    except (OSError, UnicodeError) as exc:
        if required:
            raise RuntimeError(f"publish guard: cannot read configured dictionary file {path}: {exc}") from exc
        raise
    rules: list[tuple[str, str]] = []
    for n, raw in enumerate(text.splitlines(), 1):
        value = raw.strip()
        if not value or value.startswith("#"):
            continue
        if value.startswith("ci:"):
            value = value[3:].strip()
            if not value:
                continue
            value = publication_secrets.CaseInsensitiveLiteral(value)
        rules.append((f"{label_prefix} line {n} of {path.name}", value))
    if required and not rules:
        raise RuntimeError(f"publish guard: configured dictionary file has 0 active rules: {path}")
    return rules


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.rstrip()


def _unquote_yaml_scalar(raw: str) -> str:
    value = _strip_yaml_comment(raw).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner.strip()
    return value


def _extract_projects_yaml_strings(text: str) -> list[str]:
    """Stdlib-only extractor for project names/slugs/namespaces in projects.yaml."""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        data = json.loads(stripped)
        out: list[str] = []
        for item in (data.get("projects") or []) if isinstance(data, dict) else []:
            if not isinstance(item, dict):
                continue
            if str(item.get("tag") or "").strip().lower() == "orchestra":
                continue
            for key in ("tag", "name", "write_namespace"):
                val = item.get(key)
                if isinstance(val, str) and val.strip():
                    out.append(val.strip())
            ns = item.get("namespaces")
            if isinstance(ns, dict):
                for k, v in ns.items():
                    if isinstance(k, str) and k.strip():
                        out.append(k.strip())
                    if isinstance(v, str) and v.strip():
                        out.append(v.strip())
        return out

    out = []
    item_tag = ""
    item_values: list[str] = []
    in_namespaces = False
    ns_indent = -1
    field_re = re.compile(r"^(\s*)(?:-\s+)?(tag|name|write_namespace)\s*:\s*(.*)$")
    ns_head_re = re.compile(r"^(\s*)(?:-\s+)?namespaces\s*:\s*(.*)$")
    kv_re = re.compile(r"^(\s*)([^:#\s][^:#]*?)\s*:\s*(.*)$")

    def _flush_item() -> None:
        nonlocal item_tag, item_values
        if item_values and item_tag.lower() != "orchestra":
            out.extend(item_values)
        item_tag = ""
        item_values = []

    for line in text.splitlines():
        clean = _strip_yaml_comment(line)
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        is_new_item = clean.lstrip().startswith("- ")
        if is_new_item:
            _flush_item()
            in_namespaces = False
        if in_namespaces:
            if indent <= ns_indent:
                in_namespaces = False
            else:
                m_kv = kv_re.match(clean)
                if m_kv:
                    k = _unquote_yaml_scalar(m_kv.group(2))
                    v = _unquote_yaml_scalar(m_kv.group(3))
                    if k:
                        item_values.append(k)
                    if v:
                        item_values.append(v)
                continue
        m_field = field_re.match(clean)
        if m_field:
            field_name = m_field.group(2)
            val = _unquote_yaml_scalar(m_field.group(3))
            if field_name == "tag":
                item_tag = val
            if val:
                item_values.append(val)
            continue
        m_ns = ns_head_re.match(clean)
        if m_ns:
            rest = m_ns.group(2).strip()
            if rest.startswith("{") and rest.endswith("}"):
                inner = rest[1:-1].strip()
                if inner:
                    for part in inner.split(","):
                        if ":" in part:
                            k_raw, v_raw = part.split(":", 1)
                            k = _unquote_yaml_scalar(k_raw)
                            v = _unquote_yaml_scalar(v_raw)
                            if k:
                                item_values.append(k)
                            if v:
                                item_values.append(v)
            elif not rest:
                in_namespaces = True
                ns_indent = len(m_ns.group(1))
    _flush_item()
    return out


def _extract_provider_accounts_strings(text: str) -> list[str]:
    data = json.loads(text)
    if not isinstance(data, dict):
        return []
    out: list[str] = []
    for section in ("accounts", "profiles"):
        mapping = data.get(section)
        if not isinstance(mapping, dict):
            continue
        for account_id, entry in mapping.items():
            if isinstance(account_id, str) and account_id.strip():
                out.append(account_id.strip())
            if isinstance(entry, dict):
                for key in ("display_name", "badge"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        out.append(val.strip())
    return out


_AUTO_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0400-\u04FF][A-Za-z0-9\u0400-\u04FF_-]*")


def _extract_auto_terms(raw_values: list[str]) -> list[str]:
    """Filter auto-derived terms with length >= 5, allowlist, and compound checks."""
    terms: list[str] = []
    seen_lower: set[str] = set()

    def _add(candidate: str) -> None:
        low = candidate.lower()
        if len(candidate) < AUTO_DERIVED_MIN_LEN:
            return
        if low in AUTO_DERIVED_ALLOWLIST or candidate.isdigit() or low in seen_lower:
            return
        seen_lower.add(low)
        terms.append(candidate)

    for raw in raw_values:
        for word in _AUTO_TOKEN_RE.findall(raw):
            parts = [p for p in re.split(r"[_-]+", word) if p]
            if any(p.lower() not in AUTO_DERIVED_ALLOWLIST and not p.isdigit() for p in parts):
                _add(word)
            if len(parts) > 1:
                for part in parts:
                    _add(part)
    return terms


def _auto_derived_overlay_rules(
    overlay_dir: Path,
    repo: str | Path | None = None,
) -> list[tuple[str, str]]:
    """Derive word-bounded Layer 2 terms from overlay projects.yaml & provider_accounts.json."""
    rules: list[tuple[str, str]] = []
    seen_lower: set[str] = set()

    def _append_terms(source_name: str, raw_values: list[str]) -> None:
        idx = 0
        for term in _extract_auto_terms(raw_values):
            low = term.lower()
            if low in seen_lower:
                continue
            seen_lower.add(low)
            idx += 1
            rules.append((
                f"overlay-derived term ({source_name} #{idx})",
                publication_secrets.WordBoundaryLiteral(term),
            ))

    projects_yaml = overlay_dir / "projects.yaml"
    if projects_yaml.exists():
        try:
            text = projects_yaml.read_text(encoding="utf-8")
            raw_values = _extract_projects_yaml_strings(text)
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError(
                f"publish guard: cannot parse overlay projects catalog {projects_yaml}: {exc}"
            ) from exc
        _append_terms(projects_yaml.name, raw_values)

    account_candidates: list[Path] = []
    env_accounts = os.environ.get("ORCHESTRA_PROVIDER_ACCOUNTS_FILE")
    if env_accounts:
        account_candidates.append(Path(env_accounts))
    account_candidates.extend([
        overlay_dir / "provider_accounts.json",
        overlay_dir / "data" / "provider_accounts.json",
    ])
    parent = _repo_common_parent(repo)
    if parent is not None:
        account_candidates.append(parent / "data" / "provider_accounts.json")
    account_candidates.append(publication_secrets.PLATFORM_ROOT / "data" / "provider_accounts.json")

    seen_paths: set[Path] = set()
    for candidate in account_candidates:
        if not candidate.exists():
            continue
        resolved = candidate.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)
        try:
            text = candidate.read_text(encoding="utf-8")
            raw_values = _extract_provider_accounts_strings(text)
        except (OSError, UnicodeError, ValueError) as exc:
            raise RuntimeError(
                f"publish guard: cannot parse provider accounts {candidate}: {exc}"
            ) from exc
        _append_terms(candidate.name, raw_values)

    return rules


def load_public_rules(repo: str | Path | None = None) -> list[tuple[str, str]]:
    """Load Layer 2 public-boundary rules (explicit public list + overlay security list + auto-derived)."""
    pub_path = public_list_path(repo)
    rules = _parse_rule_file(
        pub_path,
        label_prefix="public-forbidden-string",
        required=bool(getattr(pub_path, "explicit", False)),
    )
    overlay_raw = os.environ.get(OVERLAY_ENV_VAR)
    if overlay_raw:
        if "\x00" in overlay_raw or ".." in Path(overlay_raw).parts:
            raise RuntimeError(
                f"publish guard: unsafe {OVERLAY_ENV_VAR} path rejected: {overlay_raw!r}"
            )
        overlay_dir = Path(overlay_raw).resolve()
        if not overlay_dir.is_dir():
            raise RuntimeError(
                f"publish guard: configured {OVERLAY_ENV_VAR} directory not found: {overlay_dir}"
            )
        overlay_pub = (overlay_dir / OVERLAY_PUBLIC_REL_PATH).resolve()
        if not overlay_pub.is_relative_to(overlay_dir):
            raise RuntimeError(
                f"publish guard: overlay dictionary escapes {OVERLAY_ENV_VAR}: {overlay_pub}"
            )
        rules += _parse_rule_file(
            overlay_pub,
            label_prefix="public-forbidden-string",
            required=True,
        )
        rules += _auto_derived_overlay_rules(overlay_dir, repo=repo)
    return list(dict.fromkeys(rules))


def load_rules(path: Path, *, include_public: bool = True) -> list[tuple[str, str]]:
    """List entries plus local credentials (and Layer 2 public rules) when path came from list_path(repo).

    secret_scan's existing pre-push call uses this API. A missing default stop-list
    must not skip credentials; an explicitly configured env dictionary fails closed;
    a plain explicit Path keeps its list-only semantics.
    """
    if getattr(path, "is_overlay_public", False):
        # Fallback overlay security list is Layer 2, not Layer 1: skipped when
        # include_public=False (--secrets-only) and loaded via load_public_rules otherwise.
        rules: list[tuple[str, str]] = []
    else:
        rules = _parse_rule_file(
            path,
            label_prefix="forbidden-string",
            required=bool(getattr(path, "explicit", False)),
        )
    repo = getattr(path, "repo", None)
    if repo is not None:
        rules += publication_secrets.literal_rules(repo)
    if include_public and getattr(path, "from_list_path", False):
        rules += load_public_rules(repo)
    return list(dict.fromkeys(rules))


def scan_text(text: str, origin: str, rules: list[tuple[str, str]]) -> list[str]:
    return publication_secrets.findings(text, origin, rules)


def scan_patch(patch: str, rules: list[tuple[str, str]]) -> list[str]:
    """Scan added text with destination line numbers, including binary blobs as text."""
    import ast
    import re

    found = []
    path, number, start = "?", 0, 0
    old_left, new_left = 0, 0
    added: list[str] = []

    def flush() -> None:
        found.extend(publication_secrets.content_findings("\n".join(added), path, rules, start))
        added.clear()

    for line in patch.split("\n"):
        # Hunk counts distinguish file headers from added text beginning with ++.
        if old_left or new_left:
            if line.startswith("+"):
                if not added:
                    start = number
                added.append(line[1:])
                number += 1
                new_left -= 1
            elif line.startswith("-"):
                flush()
                old_left -= 1
            elif line.startswith(" "):
                flush()
                number += 1
                new_left -= 1
                old_left -= 1
            continue
        if line.startswith("+++ "):
            flush()
            raw = line[4:]
            path = (ast.literal_eval(raw) if raw.startswith('"') else raw).removeprefix("b/")
            found += scan_text(path, f"{path}:1 (path)", rules)
        elif line.startswith("@@ "):
            flush()
            match = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if not match:
                raise RuntimeError("publish guard: malformed git diff hunk")
            old_left = int(match[1]) if match[1] is not None else 1
            number = int(match[2])
            new_left = int(match[3]) if match[3] is not None else 1
    flush()
    return found


def scan_range(
    repo: str | Path,
    base: str,
    head: str,
    rules: list[tuple[str, str]],
    *,
    include_public: bool = True,
) -> list[str]:
    """Findings in what `base..head` would publish: commit messages, paths and ADDED lines.
    Removed lines are ignored — deleting a leak must not be blocked."""
    extra = publication_secrets.literal_rules(repo)
    if include_public:
        extra += load_public_rules(repo)
    rules = list(dict.fromkeys(rules + extra))

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
        if done.returncode:
            # Git diagnostics may quote a secret-bearing path or commit message.
            raise RuntimeError(f"publish guard: git {args[0]} failed")
        return done.stdout.decode("utf-8", "replace")

    empty = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    if base != empty:
        merge_base = subprocess.run(
            ["git", "-C", str(repo), "merge-base", base, head], capture_output=True,
        )
        if merge_base.returncode not in (0, 1):
            raise RuntimeError("git merge-base failed")
    revisions = (head,) if base == empty else (head, f"^{base}")
    found = []
    # Every introduced commit matters: a later deletion does not remove its secret
    # from published history. Root and merge commits also need their own patches.
    for commit in git("rev-list", *revisions).splitlines():
        message = git("show", "-s", "--format=%B", commit)
        found += publication_secrets.content_findings(message, f"commit {commit} message", rules)
        # Empty files and mode-only changes have no +++ header in a patch.
        for path in git("diff-tree", "--root", "--no-commit-id", "-r", "-m", "--no-renames",
                        "--name-only", "--diff-filter=ACMT", "-z", commit).split("\0"):
            if path:
                found += scan_text(path, f"{path}:1 (path)", rules)
                # Patches decode binary bytes lossily. Read the new blob at EACH
                # introduced commit, excluding deletions as in the text scanner.
                archive_found = _scan_archive_blob(repo, commit, path, rules)
                found += archive_found
                if archive_found:
                    # Refusal is final. In particular, do not materialize an
                    # oversized archive again as a potentially huge --text diff.
                    return list(dict.fromkeys(found))
        patch = git("show", "--format=", "--root", "--diff-merges=separate",
                    "--no-ext-diff", "--no-textconv", "--no-renames", "--text", "-U0", commit)
        found += scan_patch(patch, rules)
    return list(dict.fromkeys(found))


def scan_tree(
    repo: str | Path,
    base: str,
    head: str,
    rules: list[tuple[str, str]],
    message: str = "",
    *,
    include_public: bool = True,
) -> list[str]:
    """Findings in what a SQUASH of `base..head` publishes: the final base->head tree diff
    (new paths, added lines, archive contents) and the squash `message`. Intermediate
    commits never land, so a leak added and removed within the range does not block.
    Per-commit publication (pre-push) must keep using `scan_range`."""
    extra = publication_secrets.literal_rules(repo)
    if include_public:
        extra += load_public_rules(repo)
    rules = list(dict.fromkeys(rules + extra))

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
        if done.returncode:
            raise RuntimeError(f"publish guard: git {args[0]} failed")
        return done.stdout.decode("utf-8", "replace")

    # Diff from the fork point: changes main made since then are not this publication.
    fork = subprocess.run(["git", "-C", str(repo), "merge-base", base, head], capture_output=True)
    if fork.returncode not in (0, 1):
        raise RuntimeError("git merge-base failed")
    base = fork.stdout.decode().strip() if fork.returncode == 0 else "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    found = []
    if message:
        found += publication_secrets.content_findings(message, "squash commit message", rules)
    for path in git("diff-tree", "-r", "--no-renames", "--name-only", "--diff-filter=ACMT",
                    "-z", base, head).split("\0"):
        if path:
            found += scan_text(path, f"{path}:1 (path)", rules)
            archive_found = _scan_archive_blob(repo, head, path, rules)
            found += archive_found
            if archive_found:
                return list(dict.fromkeys(found))
    patch = git("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--text", "-U0", base, head)
    found += scan_patch(patch, rules)
    return list(dict.fromkeys(found))


def block_message(findings: list[str]) -> str:
    return (
        "PUBLISH GUARD: publication contains a local credential or forbidden string:\n  "
        + "\n  ".join(findings)
        + "\nMove the artifact to .orchestra/private/ or remove the string, then retry."
    )
