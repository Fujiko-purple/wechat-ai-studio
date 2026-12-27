"""tests.tools · 文档链接真实解析检查器回归。

先有失败用例，再实现 tools/check_docs_links.py。全部夹具位于临时目录，
不读取仓库真实文档、配置或数据。可直接运行：
python -X utf8 -B tests/tools/test_check_docs_links.py
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import check_docs_links as checker  # noqa: E402


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _try_symlink(target: Path, link: Path, *, directory: bool = False) -> bool:
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, link, target_is_directory=directory)
    except (OSError, NotImplementedError):
        return False
    return link.is_symlink()


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = checker.main(argv)
    return code, out.getvalue(), err.getvalue()


def _json(argv: list[str]) -> tuple[int, dict, str]:
    code, out, err = _run(["--json", *argv])
    assert out.strip(), f"没有 JSON 输出；stderr={err!r}"
    return code, json.loads(out), err


def test_missing_file_reports_source_line_and_nonzero_exit():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "docs/ok.md", "# 正常\n")
        bad = _write(
            root,
            "docs/broken.md",
            "\n".join([
                "# 标题",
                "",
                "导语 [好](ok.md) 和 [坏](gone.md)。",
                "",
                "![图](img/missing.png)",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(bad)])
        assert err == ""
        assert code == 1 and report["ok"] is False
        observed = [
            (x["path"], x["line"], x["kind"], x["syntax"], x["target"], x["reason"])
            for x in report["missing"]
        ]
        assert observed == [
            ("docs/broken.md", 3, "link", "inline", "gone.md", "file-not-found"),
            ("docs/broken.md", 5, "image", "inline", "img/missing.png", "file-not-found"),
        ], observed
        counts = report["counts"]
        assert counts["documents"] == 1
        assert counts["links_total"] == 3
        assert counts["local_checked"] == 3
        assert counts["missing"] == 2
        assert counts["images"] == 1
        assert report["scope"]["mode"] == "explicit"
        assert report["scope"]["files"] == ["docs/broken.md"]

        # 仅检查指定文档：没有问题的 ok.md 单独通过，不因同目录 broken.md 失败。
        code2, report2, _ = _json(["--root", str(root), str(root / "docs/ok.md")])
        assert code2 == 0 and report2["ok"] is True and report2["missing"] == []
        assert report2["scope"]["files"] == ["docs/ok.md"]
        assert report2["counts"]["documents"] == 1


def test_cli_process_exit_code_and_line_in_text_output():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        bad = _write(root, "docs/bad.md", "第一行\n第二行 [缺失](nowhere.md)\n")
        good = _write(root, "docs/good.md", "# 好\n")
        script = str(ROOT / "tools" / "check_docs_links.py")
        broken = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", script, "--root", str(root), str(bad)],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        )
        assert broken.returncode == 1, (broken.returncode, broken.stdout, broken.stderr)
        assert "docs/bad.md:2" in broken.stdout, broken.stdout
        assert "nowhere.md" in broken.stdout and "file-not-found" in broken.stdout
        assert "限制" in broken.stdout and "锚点" in broken.stdout
        healthy = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", script, "--root", str(root), str(good)],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        )
        assert healthy.returncode == 0, (healthy.returncode, healthy.stdout, healthy.stderr)
        assert "check_docs_links: OK" in healthy.stdout


def test_inline_relative_angle_escape_space_paren_and_anchor_forms():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "README.md", "# 仓库\n")
        for rel in (
            "docs/plain.md",
            "docs/with space.md",
            "docs/angle (draft).md",
            "docs/escaped(1).md",
            "docs/under_score.md",
            "docs/a+b.md",
            "docs/paren(maybe).md",
            "docs/assets/图 片.png",
        ):
            _write(root, rel, "占位\n")
        _write(
            root,
            "docs/anchors.md",
            "# 锚点目标\n\n## 目标 标题\n\n## 重复\n\n## 重复\n",
        )
        forms = _write(
            root,
            "docs/forms.md",
            "\n".join([
                "# 链接形态",
                "",
                "[普通](plain.md)",
                "[上级](../README.md)",
                "[点](./plain.md)",
                "[根相对](/docs/plain.md)",
                "[尖括号](<with space.md>)",
                '[尖括号带标题](<with space.md> "空格标题")',
                "[尖括号括号](<angle (draft).md>)",
                "[尖括号内转义](<angle \\(draft\\).md>)",
                "[转义括号](escaped\\(1\\).md)",
                "[转义下划线](under\\_score.md)",
                "[转义加号](a\\+b.md)",
                "[百分号空格](with%20space.md)",
                "[裸空格](with space.md)",
                "[平衡括号](paren(maybe).md)",
                '[双引号标题](plain.md "标题 (含括号)")',
                "[单引号标题](plain.md '标题')",
                "[括号标题](plain.md (标题))",
                "[查询与锚点](anchors.md?v=1#目标-标题)",
                "[锚点](anchors.md#目标-标题)",
                "[重复锚点](anchors.md#重复-1)",
                "[编码锚点](anchors.md#%E7%9B%AE%E6%A0%87-%E6%A0%87%E9%A2%98)",
                "[同文档](#本页标题)",
                "![图片空格](<assets/图 片.png>)",
                "",
                "## 本页标题",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(forms)])
        assert err == ""
        assert report["missing"] == [], report["missing"]
        assert code == 0 and report["ok"] is True
        counts = report["counts"]
        assert counts["local_checked"] == 23, counts
        assert counts["external_skipped"] == 0 and counts["empty_skipped"] == 0
        assert counts["links_total"] == 23
        assert counts["images"] == 1
        assert counts["anchors_checked"] == 5, counts
        assert counts["anchors_skipped"] == 0
        assert counts["definitions"] == 0 and counts["references"] == 0


def test_reference_style_definitions_and_images():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "docs/target.md", "# Target\n")
        _write(root, "docs/assets/pic one.png", "PNG")
        _write(root, "docs/assets/pic.png", "PNG")
        doc = _write(
            root,
            "docs/refs.md",
            "\n".join([
                "# 引用式",
                "",
                "[完整引用][ref-one] 与 ![图片][img-ref]",
                "[折叠引用][] 与 [快捷引用]",
                "![快捷图]",
                "[未定义][nope] 不是链接",
                "",
                '[ref-one]: target.md "标题"',
                "[img-ref]: <assets/pic one.png>",
                "[折叠引用]: target.md",
                "[快捷引用]: target.md",
                "[快捷图]: assets/pic.png",
                "[未使用]: gone.md",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(doc)])
        assert err == ""
        assert code == 1 and report["ok"] is False
        counts = report["counts"]
        assert counts["local_checked"] == 6, counts  # 5 个渲染引用 + 1 个未使用定义
        assert counts["references"] == 5, counts
        assert counts["definitions"] == 6, counts
        assert counts["images"] == 2, counts
        assert counts["anchors_checked"] == 0
        assert len(report["missing"]) == 1
        item = report["missing"][0]
        assert (item["path"], item["line"], item["kind"], item["syntax"], item["target"], item["reason"]) == (
            "docs/refs.md", 13, "definition", "definition", "gone.md", "file-not-found",
        ), item


def test_broken_reference_reported_at_usage_line_with_definition_line():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        doc = _write(
            root,
            "docs/ref-bad.md",
            "\n".join([
                "# 坏引用",
                "",
                "见 [坏引用][bad]。",
                "",
                "[bad]: missing-ref.md",
                "",
            ]),
        )
        code, report, _ = _json(["--root", str(root), str(doc)])
        assert code == 1
        assert len(report["missing"]) == 1
        item = report["missing"][0]
        assert (item["line"], item["kind"], item["syntax"], item["target"], item["reason"]) == (
            3, "link", "reference_full", "missing-ref.md", "file-not-found",
        ), item
        assert item["definition_line"] == 5, item
        assert report["counts"]["references"] == 1
        assert report["counts"]["definitions"] == 1


def test_code_comments_and_external_targets_are_skipped():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "docs/real.md", "# Real\n")
        doc = _write(
            root,
            "docs/skip.md",
            "\n".join([
                "# 跳过",
                "",
                "[真实](real.md) 与 [外链](https://example.invalid/a.md) 和 [邮件](mailto:someone@example.invalid)。",
                "",
                "```md",
                "[围栏](missing-fenced.md)",
                "```",
                "",
                "~~~",
                "![波浪围栏](missing-tilde.png)",
                "~~~",
                "",
                "行内 `[行内](missing-inline.md)` 和 ``[双反引号](missing-double.md)`` 不是链接。",
                "",
                "<!-- [注释](missing-comment.md) -->",
                "",
                "    [缩进](missing-indented.md)",
                "",
                "![数据](data:image/png;base64,AAAA) 与 [协议相对](//example.invalid/x) 与 [文件URI](file:///C:/tmp/x.md)",
                "",
                "\\[转义](missing-escaped.md) 不是链接；<https://example.invalid/auto> 自动链接不计数。",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(doc)])
        assert err == ""
        assert report["missing"] == [], report["missing"]
        assert code == 0 and report["ok"] is True
        counts = report["counts"]
        assert counts["local_checked"] == 1, counts
        assert counts["external_skipped"] == 5, counts
        assert counts["links_total"] == 6, counts
        assert counts["images"] == 1, counts
        assert counts["code_fenced_blocks"] == 2, counts
        assert counts["code_indented_blocks"] >= 1, counts
        assert counts["code_inline_spans"] == 2, counts
        assert counts["html_comments"] == 1, counts


def test_anchor_validation_scope_and_limitations():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(
            root,
            "docs/target.md",
            "\n".join([
                "# 顶层 Title!",
                "",
                "## 1. 带标点、空格 与 English",
                "",
                "## 重复",
                "",
                "## 重复",
                "",
                "## `代码` Title",
                "",
                '<a id="custom-anchor"></a>',
                '<a name="named-anchor"></a>',
                "",
                "Setext 标题",
                "------------",
                "",
            ]),
        )
        _write(root, "docs/note.txt", "见文件\n")
        _write(root, "data/hidden.md", "# 数据文档标题\n")
        src = _write(
            root,
            "docs/source.md",
            "\n".join([
                "# 锚点来源",
                "",
                "[顶层](target.md#顶层-title)",
                "[标点](target.md#1-带标点空格-与-english)",
                "[重复后缀](target.md#重复-1)",
                "[代码标题](target.md#代码-title)",
                "[显式id](target.md#custom-anchor)",
                "[显式name](target.md#named-anchor)",
                "[setext](target.md#setext-标题)",
                "[百分号](target.md#%E9%A1%B6%E5%B1%82-title)",
                "[坏锚点](target.md#不存在)",
                "[本页锚点](#本页)",
                "[本页坏锚点](#没有这个标题)",
                "[非MD片段](note.txt#第1节)",
                "[数据目录片段](../data/hidden.md#数据文档标题)",
                "[缺文件带片段](missing.md#x)",
                "",
                "## 本页",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(src)])
        assert err == ""
        assert code == 1 and report["ok"] is False
        observed = [(x["line"], x["reason"], x["target"]) for x in report["missing"]]
        assert observed == [
            (11, "anchor-not-found", "target.md#不存在"),
            (13, "anchor-not-found", "#没有这个标题"),
            (16, "file-not-found", "missing.md#x"),
        ], observed
        counts = report["counts"]
        assert counts["local_checked"] == 14, counts
        assert counts["anchors_checked"] == 11, counts
        assert counts["anchors_skipped"] == 2, counts
        assert counts["missing"] == 3, counts


def test_default_scope_checks_repository_docs_not_config_or_data():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "AGENTS.md", "# Agents\n[文档](docs/a.md)\n")
        _write(root, "README.md", "# Readme\n[文档](docs/b.md)\n")
        _write(root, "docs/a.md", "# A\n[OK](b.md)\n")
        _write(root, "docs/b.md", "# B\n")
        broken = _write(root, "docs/nested/broken.md", "# Broken\n[缺失](missing.md)\n")
        _write(root, "tools/eval/README.md", "# 工具\n[根](../../README.md)\n")
        _write(root, "config/prompts/hidden.md", "# 配置\n[缺失](missing-config.md)\n")
        _write(root, "data/hidden.md", "# 数据\n[缺失](missing-data.md)\n")
        _write(root, "tests/hidden.md", "# 夹具\n[缺失](missing-tests.md)\n")

        code, report, err = _json(["--root", str(root)])
        assert err == ""
        assert code == 1 and report["ok"] is False
        assert report["scope"]["mode"] == "default"
        expected_files = [
            "AGENTS.md",
            "README.md",
            "docs/a.md",
            "docs/b.md",
            "docs/nested/broken.md",
            "tools/eval/README.md",
        ]
        assert report["scope"]["files"] == expected_files, report["scope"]["files"]
        assert "config/" in report["scope"]["description"] and "data/" in report["scope"]["description"]
        assert report["scope"]["patterns"] == ["*.md", "docs/**/*.md", "tools/**/*.md"]
        assert report["counts"]["documents"] == 6
        assert report["counts"]["local_checked"] == 5, report["counts"]
        assert [(x["path"], x["line"], x["target"]) for x in report["missing"]] == [
            ("docs/nested/broken.md", 2, "missing.md"),
        ]
        assert str(broken.relative_to(root)).replace("\\", "/") in report["scope"]["files"]

        # 显式只检查一个文件，不连带同仓库其他目录。
        code2, report2, _ = _json(["--root", str(root), str(root / "docs/a.md")])
        assert code2 == 0 and report2["scope"]["mode"] == "explicit"
        assert report2["scope"]["files"] == ["docs/a.md"]
        assert report2["counts"]["documents"] == 1

        # 显式目录递归其 *.md，仍不进入 config/ 或 data/。
        code3, report3, _ = _json(["--root", str(root), str(root / "docs")])
        assert code3 == 1
        assert report3["scope"]["files"] == [
            "docs/a.md",
            "docs/b.md",
            "docs/nested/broken.md",
        ], report3["scope"]["files"]
        assert [x["path"] for x in report3["missing"]] == ["docs/nested/broken.md"]


def test_input_errors_and_empty_scope_are_not_false_green():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "README.md", "# ok\n")
        absent = root / "none.md"
        code, out, err = _run(["--root", str(root), str(absent)])
        assert code == 2 and out == "" and "none.md" in err, (code, out, err)

        empty = root / "empty"
        empty.mkdir()
        code, out, err = _run(["--root", str(root), str(empty)])
        assert code == 2 and out == "" and "Markdown" in err, (code, out, err)

        nodocs = root / "nodocs"
        nodocs.mkdir()
        code, out, err = _run(["--root", str(nodocs)])
        assert code == 2 and out == "" and "Markdown" in err, (code, out, err)


def test_text_output_reports_counts_scope_limitations_and_html_boundary():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        good = _write(
            root,
            "docs/good.md",
            "# 标题\n\n[外链](https://example.invalid/x) 与 [本页](#标题)\n\n<a href=\"missing.html\">原始HTML</a>\n",
        )
        code, out, err = _run(["--root", str(root), str(good)])
        assert err == ""
        assert code == 0 and "check_docs_links: OK" in out
        for needle in ("范围:", "数量:", "文档 1", "外部跳过 1", "锚点", "缺失: 0", "限制:"):
            assert needle in out, (needle, out)
        code, report, _ = _json(["--root", str(root), str(good)])
        assert code == 0 and report["missing"] == []
        assert report["counts"]["links_total"] == 2, report["counts"]
        limitations = "\n".join(report["limitations"])
        for needle in ("<a href>", "<img src>", "锚点", "GitHub", "anchors_skipped"):
            assert needle in limitations, needle

        bad = _write(root, "docs/bad-text.md", "# 坏\n\n见 [缺](missing-text.md)\n")
        code, out, err = _run(["--root", str(root), str(bad)])
        assert code == 1 and "check_docs_links: FAIL" in out and "缺失: 1" in out
        assert "docs/bad-text.md:3" in out and "file-not-found" in out and "missing-text.md" in out


def test_unmatched_backtick_does_not_hide_later_links_and_code_span_respects_blocks():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "docs/top.md", "# 顶\n\n## 17. v3 资产\n")
        doc = _write(
            root,
            "docs/ticks.md",
            "\n".join([
                "# 反引号边界",
                "",
                "依据[冻结基线 `17](top.md#17-v3-资产)和[单轮](top.md)。",
                "",
                "这里`跨行代码",
                "[代码里的假链接](missing-inside-code.md)`结束。",
                "",
                "## 未闭合标题 ` 不跨块",
                "[真实链接](top.md)",
                "",
                "[缺失](missing-later.md)",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(doc)])
        assert err == ""
        assert code == 1 and report["ok"] is False
        observed = [(x["line"], x["reason"], x["target"]) for x in report["missing"]]
        assert observed == [(11, "file-not-found", "missing-later.md")], observed
        counts = report["counts"]
        assert counts["local_checked"] == 4, counts
        assert counts["anchors_checked"] == 1, counts
        assert counts["code_inline_spans"] == 1, counts
        assert counts["missing"] == 1, counts


def test_image_inside_link_label_checks_both_targets():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "docs/real.md", "# Real\n")
        doc = _write(
            root,
            "docs/badge.md",
            "# 徽章\n\n[![徽章图](img/missing.png)](real.md)\n",
        )
        code, report, err = _json(["--root", str(root), str(doc)])
        assert err == ""
        assert code == 1 and len(report["missing"]) == 1
        item = report["missing"][0]
        assert (item["line"], item["kind"], item["syntax"], item["target"], item["reason"]) == (
            3, "image", "inline", "img/missing.png", "file-not-found",
        ), item
        assert report["counts"]["local_checked"] == 2, report["counts"]
        assert report["counts"]["images"] == 1, report["counts"]


def test_indented_list_content_links_are_not_mistaken_for_code():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder)
        _write(root, "docs/ok.md", "# OK\n")
        doc = _write(
            root,
            "docs/list.md",
            "\n".join([
                "# 列表",
                "",
                "- 第一项",
                "    [列表里的真链接](ok.md)",
                "- 第二项 [也真实](missing-list.md)",
                "",
            ]),
        )
        code, report, err = _json(["--root", str(root), str(doc)])
        assert err == ""
        assert code == 1
        assert [(x["line"], x["target"], x["reason"]) for x in report["missing"]] == [
            (5, "missing-list.md", "file-not-found"),
        ], report["missing"]
        assert report["counts"]["local_checked"] == 2, report["counts"]
        assert report["counts"]["code_indented_blocks"] == 0, report["counts"]


def test_anchor_read_allowed_rejects_outside_root_and_unc_paths():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        base = Path(folder).resolve()
        root = base / "repo"
        root.mkdir()
        inside = _write(root, "docs/inside.md", "# 内部\n")
        data = _write(root, "data/secret.md", "# 数据\n")
        outside = _write(base, "outside/secret.md", "# 外部\n")
        assert checker._anchor_read_allowed(inside.resolve(), root) is True
        assert checker._anchor_read_allowed(data.resolve(), root) is False
        assert checker._anchor_read_allowed(outside.resolve(), root) is False
        original_is_file = Path.is_file

        def guarded_is_file(self):
            if "server.invalid" in str(self).lower():
                raise AssertionError("UNC path reached Path.is_file")
            return original_is_file(self)

        with mock.patch.object(Path, "is_file", guarded_is_file):
            assert checker._anchor_read_allowed(Path(r"\\server.invalid\share\secret.md"), root) is False
            assert checker._anchor_read_allowed(Path("//server.invalid/share/secret.md"), root) is False


def test_outside_root_targets_are_skipped_without_read_or_missing():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        base = Path(folder).resolve()
        root = base / "repo"
        _write(root, "docs/ok.md", "# OK\n")
        secret = _write(base, "other/secret.md", "# Secret\n\n## deep\n")
        _write(base, "other/plain.txt", "plain\n")
        src = _write(
            root,
            "docs/source.md",
            "\n".join([
                "# 源",
                "",
                "[跨仓带锚点](../../other/secret.md#deep)",
                "[跨仓无锚点](../../other/plain.txt)",
                "[合法](ok.md#ok)",
                "",
            ]),
        )
        original = Path.read_text

        def guarded(self, *args, **kwargs):
            if self.resolve() == secret.resolve():
                raise AssertionError("read out-of-root target content")
            return original(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", guarded):
            report = checker.check_documents([src], root=root)
        assert report["missing"] == [] and report["ok"] is True
        counts = report["counts"]
        assert counts["documents"] == 1 and counts["local_checked"] == 3, counts
        assert counts["anchors_checked"] == 1 and counts["anchors_skipped"] == 1, counts
        assert counts["targets_skipped"] == 2 and counts["external_skipped"] == 0, counts
        skipped_targets = [x for x in report["skipped"] if x.get("type") == "target"]
        assert len(skipped_targets) == 2, report["skipped"]
        assert all(x.get("reason") == "outside-root" for x in skipped_targets), skipped_targets
        assert {(x["line"], x["target"]) for x in skipped_targets} == {
            (3, "../../other/secret.md#deep"),
            (4, "../../other/plain.txt"),
        }, skipped_targets


def test_explicit_outside_root_file_and_directory_are_rejected_without_read():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        base = Path(folder).resolve()
        root = base / "repo"
        allowed = _write(root, "docs/a.md", "# A\n")
        outside = base / "other"
        secret = _write(outside, "secret.md", "# Secret\n\n[坏](missing-outside.md)\n")
        deep = _write(outside, "nested/deep.md", "# Deep\n\n[坏](missing-deep.md)\n")
        original = Path.read_text
        blocked = {secret.resolve(), deep.resolve()}

        def guarded(self, *args, **kwargs):
            if self.resolve() in blocked:
                raise AssertionError("read out-of-root source: " + str(self))
            return original(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", guarded):
            for target in (secret, outside, outside / "nested"):
                try:
                    checker.check_documents([target], root=root)
                except checker.InputError as exc:
                    assert "outside-root" in str(exc), str(exc)
                else:
                    raise AssertionError("outside-root source accepted: " + str(target))
            report = checker.check_documents([allowed, secret], root=root)
            assert report["ok"] is True and report["missing"] == []
            assert report["scope"]["files"] == ["docs/a.md"], report["scope"]
            assert report["counts"]["documents"] == 1
            assert report["counts"]["sources_skipped"] == 1
            assert [
                x.get("reason") for x in report["skipped"] if x.get("type") == "source"
            ] == ["outside-root"], report["skipped"]

            report2 = checker.check_documents([root / "docs", outside / "nested"], root=root)
            assert report2["ok"] is True and report2["missing"] == []
            assert report2["scope"]["files"] == ["docs/a.md"], report2["scope"]
            assert report2["counts"]["documents"] == 1
            assert any(
                x.get("type") == "source" and x.get("reason") == "outside-root"
                for x in report2["skipped"]
            ), report2["skipped"]


def test_explicit_root_scan_prunes_data_config_and_denies_their_sources():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        base = Path(folder).resolve()
        root = base / "repo"
        allowed = _write(root, "docs/a.md", "# A\n")
        bad_data = _write(root, "data/secret.md", "# 数据\n\n[坏](missing-data.md)\n")
        _write(root, "data/sub/deep.md", "# 深\n\n[坏](missing-deep.md)\n")
        bad_config = _write(root, "config/secret.md", "# 配置\n\n[坏](missing-config.md)\n")
        original = Path.read_text
        blocked = {bad_data.resolve(), (root / "data/sub/deep.md").resolve(), bad_config.resolve()}

        def guarded(self, *args, **kwargs):
            if self.resolve() in blocked:
                raise AssertionError("read data/config source: " + str(self))
            return original(self, *args, **kwargs)

        original_scandir = os.scandir
        denied_dirs = {
            os.path.normcase(os.path.abspath(str(root / "data"))),
            os.path.normcase(os.path.abspath(str(root / "config"))),
        }

        def guarded_scandir(path="."):
            if os.path.normcase(os.path.abspath(str(path))) in denied_dirs:
                raise AssertionError("entered denied directory: " + str(path))
            return original_scandir(path)

        with (
            mock.patch.object(Path, "read_text", guarded),
            mock.patch("os.scandir", guarded_scandir),
        ):
            report = checker.check_documents([root], root=root)
            assert report["scope"]["mode"] == "explicit"
            assert report["scope"]["files"] == ["docs/a.md"], report["scope"]
            assert report["ok"] is True and report["missing"] == []
            assert report["counts"]["documents"] == 1
            assert report["counts"]["sources_skipped"] >= 2, report["counts"]
            source_skips = [x for x in report["skipped"] if x.get("type") == "source"]
            assert sum(1 for x in source_skips if x.get("reason") == "denied-directory") >= 2, source_skips

            for bad in (bad_data, bad_config, root / "data", root / "config", root / "data/sub"):
                try:
                    checker.check_documents([bad], root=root)
                except checker.InputError as exc:
                    assert "denied-directory" in str(exc), str(exc)
                else:
                    raise AssertionError("data/config source accepted: " + str(bad))

            report2 = checker.check_documents([allowed, bad_data], root=root)
            assert report2["ok"] is True and report2["missing"] == []
            assert report2["scope"]["files"] == ["docs/a.md"], report2["scope"]
            assert report2["counts"]["documents"] == 1 and report2["counts"]["sources_skipped"] == 1
            assert any(
                x.get("type") == "source"
                and x.get("reason") == "denied-directory"
                and "data" in str(x.get("path", "")).replace("\\", "/")
                for x in report2["skipped"]
            ), report2["skipped"]


def test_default_scope_rejects_symlink_escapes_and_denied_symlink_sources():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        base = Path(folder).resolve()
        root = base / "repo"
        _write(root, "docs/a.md", "# A\n")
        data_hidden = _write(root, "data/hidden.md", "# data\n\n[坏](missing-data.md)\n")
        secret = _write(base, "other/secret.md", "# Secret\n\n[坏](missing-outside.md)\n")
        inner = _write(base, "other/nested/inner.md", "# Inner\n\n[坏](missing-inner.md)\n")
        made_out = _try_symlink(secret, root / "docs" / "escape.md")
        made_data = _try_symlink(data_hidden, root / "docs" / "to-data.md")
        made_dir = _try_symlink(base / "other", root / "docs" / "escape-dir", directory=True)
        if not (made_out or made_data or made_dir):
            return
        original = Path.read_text
        blocked = {secret.resolve(), inner.resolve(), data_hidden.resolve()}

        def guarded(self, *args, **kwargs):
            if self.resolve() in blocked:
                raise AssertionError("read escaped/denied source: " + str(self))
            return original(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", guarded):
            report = checker.check_documents(root=root)
            assert report["scope"]["mode"] == "default"
            assert report["scope"]["files"] == ["docs/a.md"], report["scope"]
            assert report["ok"] is True and report["missing"] == []
            assert report["counts"]["documents"] == 1
            reasons = [x.get("reason") for x in report["skipped"] if x.get("type") == "source"]
            if made_out:
                assert "outside-root" in reasons, reasons
            if made_data:
                assert "denied-directory" in reasons, reasons
            assert report["counts"]["sources_skipped"] >= int(made_out) + int(made_data)
            if made_dir:
                assert not any("escape-dir" in f for f in report["scope"]["files"])

            report2 = checker.check_documents([root / "docs"], root=root)
            assert report2["scope"]["files"] == ["docs/a.md"], report2["scope"]
            assert report2["ok"] is True and report2["missing"] == []
            reasons2 = [x.get("reason") for x in report2["skipped"] if x.get("type") == "source"]
            if made_out:
                assert "outside-root" in reasons2, reasons2
            if made_data:
                assert "denied-directory" in reasons2, reasons2


def test_unc_targets_including_percent_decoded_never_touch_filesystem():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        root = Path(folder).resolve()
        _write(root, "docs/ok.md", "# OK\n")
        doc = _write(
            root,
            "docs/unc.md",
            "\n".join([
                "# UNC",
                "",
                "[反斜杠编码](%5C%5Cserver.invalid%5Cshare%5Csecret.md)",
                r"[四反斜杠](\\\\server.invalid\\share\\secret.md)",
                "[斜杠编码](%2F%2Fserver.invalid%2Fshare%2Fsecret.md)",
                "[混合编码](/%5Cserver.invalid/share/secret.md)",
                "[合法](ok.md)",
                "",
            ]),
        )
        original_exists = Path.exists
        original_is_file = Path.is_file
        original_resolve = Path.resolve
        original_read_text = Path.read_text

        def touched(path_object) -> bool:
            return "server.invalid" in str(path_object).lower()

        def guarded_exists(self):
            if touched(self):
                raise AssertionError("UNC target reached Path.exists: " + str(self))
            return original_exists(self)

        def guarded_is_file(self):
            if touched(self):
                raise AssertionError("UNC target reached Path.is_file: " + str(self))
            return original_is_file(self)

        def guarded_resolve(self, *args, **kwargs):
            if touched(self):
                raise AssertionError("UNC target reached Path.resolve: " + str(self))
            return original_resolve(self, *args, **kwargs)

        def guarded_read_text(self, *args, **kwargs):
            if touched(self):
                raise AssertionError("UNC target reached Path.read_text: " + str(self))
            return original_read_text(self, *args, **kwargs)

        with (
            mock.patch.object(Path, "exists", guarded_exists),
            mock.patch.object(Path, "is_file", guarded_is_file),
            mock.patch.object(Path, "resolve", guarded_resolve),
            mock.patch.object(Path, "read_text", guarded_read_text),
        ):
            report = checker.check_documents([doc], root=root)
        assert report["ok"] is True and report["missing"] == []
        counts = report["counts"]
        assert counts["external_skipped"] == 4, counts
        assert counts["local_checked"] == 1, counts
        assert counts["targets_skipped"] == 4, counts
        assert counts["anchors_skipped"] == 0, counts
        skipped_targets = [x for x in report["skipped"] if x.get("type") == "target"]
        assert len(skipped_targets) == 4 and all(
            x.get("reason") == "unc-address" for x in skipped_targets
        ), skipped_targets


def test_symlink_target_escape_is_skipped_without_reading_anchor_target():
    with tempfile.TemporaryDirectory(prefix="wxbot-doclinks-") as folder:
        base = Path(folder).resolve()
        root = base / "repo"
        _write(root, "docs/ok.md", "# OK\n")
        secret = _write(base, "other/secret.md", "# Secret\n\n## hidden\n")
        link = root / "docs" / "escape.md"
        if not _try_symlink(secret, link):
            return
        src = _write(
            root,
            "docs/source.md",
            "\n".join([
                "# 源",
                "",
                "[越过符号链接](escape.md#hidden)",
                "[越过符号链接无锚](escape.md)",
                "[合法](ok.md#ok)",
                "",
            ]),
        )
        assert checker._anchor_read_allowed(link, root) is False
        original = Path.read_text

        def guarded(self, *args, **kwargs):
            if self.resolve() == secret.resolve():
                raise AssertionError("read out-of-root anchor target via symlink")
            return original(self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", guarded):
            report = checker.check_documents([src], root=root)
        assert report["ok"] is True and report["missing"] == []
        counts = report["counts"]
        assert counts["documents"] == 1 and counts["local_checked"] == 3, counts
        assert counts["anchors_checked"] == 1 and counts["anchors_skipped"] == 1, counts
        assert counts["targets_skipped"] == 2, counts
        skipped_targets = [x for x in report["skipped"] if x.get("type") == "target"]
        assert len(skipped_targets) == 2, report["skipped"]
        assert all(x.get("reason") == "outside-root" for x in skipped_targets), skipped_targets
        assert {x["line"] for x in skipped_targets} == {3, 4}


if __name__ == "__main__":
    tests = [
        (name, fn)
        for name, fn in sorted(globals().items())
        if name.startswith("test_") and callable(fn)
    ]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed} passed, {failed} failed")
    raise SystemExit(1 if failed else 0)
