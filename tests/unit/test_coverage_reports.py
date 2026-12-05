"""The built-in readers of coverage report files: what they count, and what they refuse."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from hermetic.contract.coverage import CodeCoverage
from hermetic.coverage.reports import (
    BUILTIN_COVERAGE_SOURCES,
    CoberturaReport,
    JacocoReport,
    LcovReport,
    ReportFile,
    _xml,
)
from hermetic.coverage.sources import CoverageSourceError

LCOV = """TN:
SF:src/a.py
DA:1,1
DA:2,0
DA:3,2,abcdef
BRDA:1,0,0,1
BRDA:1,0,1,-
LF:3
LH:2
end_of_record
SF:src/b.py
DA:1,0
end_of_record
"""

COBERTURA = """<?xml version="1.0" ?>
<coverage version="7.4" lines-valid="3" lines-covered="2" branches-valid="2" branches-covered="1">
 <packages><package name="p"><classes>
  <class name="a" filename="src/a.py">
   <methods><method name="m"><lines><line number="1" hits="1"/></lines></method></methods>
   <lines>
    <line number="1" hits="1"/>
    <line number="2" hits="0" branch="true" condition-coverage="50% (1/2)"/>
   </lines>
  </class>
  <class name="b" filename="src/b.py"><lines><line number="1" hits="3"/></lines></class>
 </classes></package></packages>
</coverage>
"""

JACOCO = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<report name="svc">
 <package name="com/acme">
  <sourcefile name="A.java">
   <counter type="INSTRUCTION" missed="9" covered="9"/>
   <counter type="LINE" missed="1" covered="3"/>
  </sourcefile>
  <sourcefile name="NoLines.java"><counter type="BRANCH" missed="0" covered="1"/></sourcefile>
 </package>
 <counter type="LINE" missed="2" covered="6"/>
 <counter type="BRANCH" missed="1" covered="1"/>
</report>
"""


def read(
    cls: type[ReportFile], tmp_path: Path, text: str | bytes, name: str = "report"
) -> CodeCoverage:
    path = tmp_path / name
    source = cls(str(path))
    source.begin()  # the report is written during the run, after it began
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return source.collect()


def refused(cls: type[ReportFile], tmp_path: Path, text: str | bytes, match: str) -> None:
    with pytest.raises(CoverageSourceError, match=match):
        read(cls, tmp_path, text)


def test_the_builtin_kinds() -> None:
    assert {
        "lcov": LcovReport,
        "cobertura": CoberturaReport,
        "jacoco": JacocoReport,
    } == BUILTIN_COVERAGE_SOURCES


# --- lcov ---


def test_an_lcov_report_is_counted_by_its_lines_and_branches(tmp_path: Path) -> None:
    code = read(LcovReport, tmp_path, LCOV)
    assert (code.lines_covered, code.lines_total) == (2, 4)
    assert (code.branches_covered, code.branches_total) == (1, 2)
    assert code.tool == "lcov" and code.source.startswith("lcov:")
    assert {f.path: (f.lines_covered, f.lines_total) for f in code.files} == {
        "src/a.py": (2, 3),
        "src/b.py": (0, 1),
    }


def test_an_lcov_report_without_branches_has_none(tmp_path: Path) -> None:
    code = read(LcovReport, tmp_path, "SF:a\nDA:1,1\nend_of_record\n")
    assert code.branches_covered is None and code.branches_total is None


def test_a_line_or_branch_seen_twice_counts_once_and_a_hit_wins(tmp_path: Path) -> None:
    text = "SF:a\nDA:1,0\nDA:1,4\nBRDA:1,0,0,-\nBRDA:1,0,0,2\nend_of_record\nSF:a\nDA:2,0\n"
    code = read(LcovReport, tmp_path, text)
    assert (code.lines_covered, code.lines_total) == (1, 2)  # one file `a`, lines 1 and 2
    assert (code.branches_covered, code.branches_total) == (1, 1)


def test_lcov_data_outside_a_record_is_ignored(tmp_path: Path) -> None:
    code = read(LcovReport, tmp_path, "DA:1,1\nBRDA:1,0,0,1\nSF:a\nDA:1,1\nend_of_record\nDA:2,1\n")
    assert (code.lines_covered, code.lines_total) == (1, 1)
    assert code.branches_total is None


@pytest.mark.parametrize("bad", ["DA:x,1", "DA:1", "DA:1,y", "BRDA:1,0,0", "BRDA:1,0,0,z"])
def test_a_malformed_lcov_line_is_refused_without_quoting_it(tmp_path: Path, bad: str) -> None:
    with pytest.raises(CoverageSourceError, match="line 2 of the lcov report is not valid") as e:
        read(LcovReport, tmp_path, f"SF:a\n{bad}\n")
    assert bad not in str(e.value)


def test_a_file_that_is_not_lcov_is_refused(tmp_path: Path) -> None:
    refused(LcovReport, tmp_path, "hello\nworld\n", "names no source file")
    refused(LcovReport, tmp_path, b"", "names no source file")


def test_lcov_bytes_that_are_not_text_do_not_fail_the_read(tmp_path: Path) -> None:
    code = read(LcovReport, tmp_path, b"SF:caf\xe9.py\nDA:1,1\nend_of_record\n")
    assert code.files[0].path.startswith("caf")


# --- cobertura ---


def test_a_cobertura_report_counts_a_class_lines_once(tmp_path: Path) -> None:
    code = read(CoberturaReport, tmp_path, COBERTURA)
    assert (code.lines_covered, code.lines_total) == (2, 3)
    assert (code.branches_covered, code.branches_total) == (1, 2)
    assert code.tool == "Cobertura"
    assert {f.path for f in code.files} == {"src/a.py", "src/b.py"}


def test_a_cobertura_class_name_can_repeat_across_classes(tmp_path: Path) -> None:
    xml = (
        '<coverage><class filename="A.java"><lines><line number="1" hits="1"/></lines></class>'
        '<class filename="A.java"><lines><line number="1" hits="0"/>'
        '<line number="2" hits="0"/></lines></class></coverage>'
    )
    code = read(CoberturaReport, tmp_path, xml)
    assert (code.lines_covered, code.lines_total) == (1, 2)
    assert [f.path for f in code.files] == ["A.java"]


def test_cobertura_branches_fall_back_to_the_totals_it_states(tmp_path: Path) -> None:
    xml = (
        '<coverage branches-valid="4" branches-covered="3"><class filename="a">'
        '<lines><line number="1" hits="1"/></lines></class></coverage>'
    )
    code = read(CoberturaReport, tmp_path, xml)
    assert (code.branches_covered, code.branches_total) == (3, 4)


def test_a_cobertura_report_that_measured_no_branches_has_none(tmp_path: Path) -> None:
    xml = (
        '<coverage branches-valid="0" branches-covered="0"><class>'
        '<lines><line number="1" hits="1" branch="true"/></lines></class></coverage>'
    )
    code = read(CoberturaReport, tmp_path, xml)
    assert code.branches_covered is None
    assert code.files[0].path == "(unnamed)"


def test_cobertura_totals_that_cannot_be_are_refused(tmp_path: Path) -> None:
    xml = (
        '<coverage branches-valid="2" branches-covered="5"><class filename="a">'
        '<lines><line number="1" hits="1"/></lines></class></coverage>'
    )
    refused(CoberturaReport, tmp_path, xml, "inconsistent")


@pytest.mark.parametrize(
    "line",
    [
        '<line number="x" hits="1"/>',
        '<line number="1" hits="-1"/>',
        '<line number="1"/>',
        '<line hits="1"/>',
    ],
)
def test_a_cobertura_line_with_a_bad_count_is_refused(tmp_path: Path, line: str) -> None:
    xml = f'<coverage><class filename="a"><lines>{line}</lines></class></coverage>'
    refused(CoberturaReport, tmp_path, xml, "invalid")


def test_a_cobertura_report_with_the_wrong_root_or_no_class_is_refused(tmp_path: Path) -> None:
    refused(CoberturaReport, tmp_path, "<report/>", "does not start with <coverage>")
    refused(CoberturaReport, tmp_path, "<coverage/>", "lists no class")


# --- jacoco ---


def test_a_jacoco_report_is_read_from_its_own_counters(tmp_path: Path) -> None:
    code = read(JacocoReport, tmp_path, JACOCO)
    assert (code.lines_covered, code.lines_total) == (6, 8)  # the report's totals
    assert (code.branches_covered, code.branches_total) == (1, 2)
    assert code.tool == "JaCoCo"
    assert [(f.path, f.lines_covered, f.lines_total) for f in code.files] == [
        ("com/acme/A.java", 3, 4)
    ]  # a source file with no line counter is left out


def test_a_jacoco_report_without_totals_adds_its_files_up(tmp_path: Path) -> None:
    xml = (
        '<report><package><sourcefile name="A.java"><counter type="LINE" missed="1" '
        'covered="1"/></sourcefile></package></report>'
    )
    code = read(JacocoReport, tmp_path, xml)
    assert (code.lines_covered, code.lines_total) == (1, 2)
    assert code.files[0].path == "A.java"
    assert code.branches_covered is None


def test_a_jacoco_report_reads_packages_under_groups_at_any_depth(tmp_path: Path) -> None:
    file = '<sourcefile name="{}.java"><counter type="LINE" missed="1" covered="{}"/></sourcefile>'
    xml = (
        '<report name="all"><group name="a"><package name="p">' + file.format("A", 1)
        + '</package><group name="b"><package name="q">' + file.format("B", 2)
        + "</package></group></group>"
        '<package name="r">' + file.format("C", 3) + "</package></report>"
    )  # fmt: skip
    code = read(JacocoReport, tmp_path, xml)
    assert sorted((f.path, f.lines_covered, f.lines_total) for f in code.files) == [
        ("p/A.java", 1, 2),
        ("q/B.java", 2, 3),
        ("r/C.java", 3, 4),
    ]
    assert (code.lines_covered, code.lines_total) == (6, 9)  # no totals of its own: added up


def test_a_jacoco_group_with_its_own_counters_does_not_replace_the_reports(
    tmp_path: Path,
) -> None:
    xml = (
        '<report><group name="g"><package name="p"><sourcefile name="A.java">'
        '<counter type="LINE" missed="1" covered="1"/></sourcefile></package>'
        '<counter type="LINE" missed="1" covered="1"/></group>'
        '<counter type="LINE" missed="5" covered="5"/></report>'
    )
    code = read(JacocoReport, tmp_path, xml)
    assert (code.lines_covered, code.lines_total) == (5, 10)  # the report's, not the group's
    assert [f.path for f in code.files] == ["p/A.java"]


def test_a_jacoco_report_whose_groups_hold_no_line_counter_is_refused(tmp_path: Path) -> None:
    refused(
        JacocoReport,
        tmp_path,
        '<report><group name="g"><package name="p"><sourcefile name="A.java"/></package>'
        "</group></report>",
        "no line counter",
    )


def test_a_jacoco_report_with_no_line_counter_is_refused(tmp_path: Path) -> None:
    refused(JacocoReport, tmp_path, "<report/>", "no line counter")
    refused(JacocoReport, tmp_path, "<coverage/>", "does not start with <report>")
    refused(
        JacocoReport,
        tmp_path,
        '<report><counter type="LINE" missed="x" covered="1"/></report>',
        "invalid missed count",
    )


# --- hostile and broken XML ---

BILLION_LAUGHS = (
    '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
    '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
    "<coverage>&lol2;</coverage>"
)
EXTERNAL = '<!DOCTYPE c [<!ENTITY x SYSTEM "file:///etc/passwd">]><coverage>&x;</coverage>'


@pytest.mark.parametrize("cls", [CoberturaReport, JacocoReport])
@pytest.mark.parametrize(
    "xml",
    [
        BILLION_LAUGHS,
        EXTERNAL,
        "<!doctype coverage><coverage/>",  # not the DOCTYPE any tool writes
        "<!DOCTYPE coverage [ ]><coverage/>",
        '<!DOCTYPE coverage SYSTEM "x.dtd" [<!ELEMENT coverage ANY>]><coverage/>',
        "<!DOCTYPE coverage><coverage><!DOCTYPE b [ ]></coverage>",
        '<!ENTITY x "y"><coverage/>',
        "<coverage><!  DOCTYPE x></coverage>",
    ],
)
def test_xml_with_an_entity_or_internal_subset_is_refused_before_parsing(
    cls: type[ReportFile], tmp_path: Path, xml: str
) -> None:
    refused(cls, tmp_path, xml, "declares an entity or a DOCTYPE with an internal subset")


JACOCO_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<!DOCTYPE report PUBLIC "-//JACOCO//DTD Report 1.1//EN" "report.dtd">'
)
COBERTURA_HEADER = (
    '<?xml version="1.0" ?>\n'
    '<!DOCTYPE coverage SYSTEM "http://cobertura.sourceforge.net/xml/coverage-04.dtd">\n'
)


def test_a_jacoco_report_with_its_real_doctype_is_read(tmp_path: Path) -> None:
    code = read(JacocoReport, tmp_path, JACOCO_HEADER + JACOCO.split("?>", 1)[1])
    assert (code.lines_covered, code.lines_total) == (6, 8)


def test_a_cobertura_report_with_its_real_doctype_is_read(tmp_path: Path) -> None:
    code = read(CoberturaReport, tmp_path, COBERTURA_HEADER + COBERTURA.split("?>", 1)[1])
    assert (code.lines_covered, code.lines_total) == (2, 3)


def test_a_local_dtd_a_doctype_names_is_never_read(tmp_path: Path) -> None:
    # Were the DTD read, its default for `x` would show on the root.
    dtd = tmp_path / "evil.dtd"
    dtd.write_text('<!ELEMENT coverage ANY><!ATTLIST coverage x CDATA "from-the-dtd">')
    text = f'<!DOCTYPE coverage SYSTEM "{dtd.as_uri()}"><coverage/>'
    assert "x" not in _xml(text.encode(), "Cobertura").attrib


def test_a_dtd_url_a_doctype_names_is_never_fetched() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}/x.dtd"
        text = f'<!DOCTYPE coverage SYSTEM "{url}"><coverage/>'
        assert _xml(text.encode(), "Cobertura").tag == "coverage"
        with pytest.raises(BlockingIOError):
            listener.accept()  # nobody connected


@pytest.mark.parametrize("cls", [CoberturaReport, JacocoReport])
def test_xml_in_another_encoding_cannot_hide_a_declaration(
    cls: type[ReportFile], tmp_path: Path
) -> None:
    # UTF-16 would hide `<!DOCTYPE` from a search of the bytes: only UTF-8 is read
    refused(cls, tmp_path, BILLION_LAUGHS.encode("utf-16"), "not UTF-8")


@pytest.mark.parametrize("cls", [CoberturaReport, JacocoReport])
def test_xml_that_declares_another_encoding_is_read_as_utf8(
    cls: type[ReportFile], tmp_path: Path
) -> None:
    xml = '<?xml version="1.0" encoding="cp037"?><report/>'
    refused(cls, tmp_path, xml, "does not start with|no line counter")


@pytest.mark.parametrize("cls", [CoberturaReport, JacocoReport])
@pytest.mark.parametrize("xml", ["<coverage>", "not xml", "<a></b>", ""])
def test_xml_that_is_not_well_formed_is_refused(
    cls: type[ReportFile], tmp_path: Path, xml: str
) -> None:
    refused(cls, tmp_path, xml, "not valid XML")


def test_a_report_with_a_utf8_byte_order_mark_is_read(tmp_path: Path) -> None:
    code = read(CoberturaReport, tmp_path, b"\xef\xbb\xbf" + COBERTURA.encode())
    assert code.lines_total == 3


def test_deeply_nested_xml_is_refused_or_read_but_never_crashes(tmp_path: Path) -> None:
    xml = "<coverage>" + "<a>" * 100_000 + "</a>" * 100_000 + "</coverage>"
    try:
        read(CoberturaReport, tmp_path, xml)
    except CoverageSourceError as exc:
        assert "lists no class" in str(exc) or "not valid XML" in str(exc)


# --- where the report is ---


def test_a_report_larger_than_the_limit_is_refused_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.coverage.reports.MAX_REPORT_BYTES", 20)
    refused(LcovReport, tmp_path, LCOV, "larger than 0 MiB")
    assert read(LcovReport, tmp_path, "SF:a\nend_of_record\n").lines_total == 0  # 18 bytes: fits


def test_the_limit_is_tens_of_mebibytes() -> None:
    from hermetic.coverage.reports import MAX_REPORT_BYTES

    assert MAX_REPORT_BYTES == 32 * 1024 * 1024


def test_a_missing_report_says_so_at_collect_not_when_made(tmp_path: Path) -> None:
    source = LcovReport(str(tmp_path / "later.lcov"))  # made before the service wrote it
    source.begin()
    with pytest.raises(CoverageSourceError, match=r"no lcov report at .*later.lcov"):
        source.collect()
    (tmp_path / "later.lcov").write_text(LCOV)
    assert source.collect().lines_total == 4


def test_a_report_left_by_an_earlier_run_is_not_this_runs(tmp_path: Path) -> None:
    path = tmp_path / "old.lcov"
    path.write_text(LCOV)
    source = LcovReport(str(path))
    source.begin()
    with pytest.raises(CoverageSourceError, match="was not written during the run"):
        source.collect()
    path.write_text(LCOV + "SF:c\nDA:1,1\nend_of_record\n")  # rewritten: the size differs
    assert source.collect().lines_total == 5


def test_something_that_is_not_a_regular_file_is_refused(tmp_path: Path) -> None:
    source = LcovReport(str(tmp_path))
    source.begin()
    with pytest.raises(CoverageSourceError, match="is not a regular file"):
        source.collect()


def test_a_report_that_cannot_be_opened_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "r.lcov"
    path.write_text(LCOV)
    source = LcovReport(str(path))
    source.begin()
    path.write_text(LCOV + LCOV)

    def refuse(*args: object, **kwargs: object) -> int:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("hermetic.coverage.reports.os.open", refuse)
    with pytest.raises(CoverageSourceError, match=r"cannot read .*: Permission denied"):
        source.collect()


def test_a_report_that_fails_while_being_read_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "r.lcov"
    path.write_text(LCOV)

    def fail(*args: object) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr("hermetic.coverage.reports.os.read", fail)
    with pytest.raises(CoverageSourceError, match=r"cannot read .*: Input/output error"):
        LcovReport(str(path)).collect()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_a_symbolic_link_is_not_followed_as_the_last_part_of_the_path(tmp_path: Path) -> None:
    secret = tmp_path / "host.lcov"
    secret.write_text(LCOV)
    link = tmp_path / "r.lcov"
    link.symlink_to(secret)
    source = LcovReport(str(link))
    source.begin()
    with pytest.raises(CoverageSourceError, match="is a symbolic link, not read") as raised:
        source.collect()
    assert "SF:" not in str(raised.value)
    link.unlink()
    link.symlink_to(tmp_path / "nowhere")  # a dangling link is refused the same way
    with pytest.raises(CoverageSourceError, match="is a symbolic link, not read"):
        source.collect()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_is_refused_without_waiting_for_a_writer(tmp_path: Path) -> None:
    fifo = tmp_path / "r.lcov"
    os.mkfifo(fifo)
    source = LcovReport(str(fifo))
    source.begin()  # does not open it
    with pytest.raises(CoverageSourceError, match="is not a regular file"):
        source.collect()


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
def test_a_report_swapped_for_a_link_after_begin_is_not_read(tmp_path: Path) -> None:
    path = tmp_path / "r.lcov"
    path.write_text(LCOV)
    source = LcovReport(str(path))
    source.begin()
    path.unlink()
    path.symlink_to(tmp_path)  # a link to a directory, or a host file, in its place
    with pytest.raises(CoverageSourceError, match="symbolic link"):
        source.collect()


def test_the_base_reader_has_nothing_to_parse() -> None:
    with pytest.raises(NotImplementedError):
        ReportFile("x").parse(b"")
