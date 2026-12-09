"""Unit tests for build_review_md.py. Stdlib only: python3 -m unittest discover -s .github/scripts"""
import json
import random
import os
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build_review_md as brm  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_review_md.py")
SHA = b"a" * 40


def raw(*records):
    """records: (mode, status, path[str]) -> `git diff --raw -z` bytes."""
    out = b""
    for mode, status, path in records:
        out += (":000000 %s %s %s %s" % (mode, "0" * 40, SHA.decode(), status.decode())).encode() + b"\0"
        out += path.encode() + b"\0"
    return out


def plan(*records, pr=7):
    return brm.plan_targets(brm.parse_raw(raw(*records)), pr, lambda sha: 10)


def fenced_blocks_ok(md):
    """Minimal CommonMark fence check: every opened fence is closed by a line of >= as many backticks."""
    open_len = None
    for line in md.split("\n"):
        m = re.match(r"^(`{3,})(.*)$", line)
        if open_len is None:
            if m:
                open_len = len(m.group(1))
        elif m and len(m.group(1)) >= open_len and m.group(2).strip() == "":
            open_len = None
    return open_len is None


class TextHelpers(unittest.TestCase):
    def test_cut_never_splits_utf8_characters(self):
        text = "аб" * 10 + "€" + "😀"            # 2-, 3- and 4-byte characters
        for cap in range(0, brm.blen(text) + 3):
            kept = brm.cut(text, cap)
            self.assertLessEqual(brm.blen(kept), cap)
            self.assertTrue(text.startswith(kept))
            # maximal: adding the next character would not fit
            if len(kept) < len(text):
                self.assertGreater(brm.blen(kept + text[len(kept)]), cap)

    def test_cut_with_zero_or_negative_cap(self):
        for cap in (0, -1, -5, -10 ** 6):
            self.assertEqual(brm.cut("abcdef", cap), "")
            self.assertEqual(brm.cut("я😀", cap), "")
            self.assertEqual(brm.cut("", cap), "")

    def test_code_span_for_odd_paths(self):
        self.assertEqual(brm.code_span("a.txt"), "`a.txt`")
        self.assertEqual(brm.code_span("a`b.txt"), "``a`b.txt``")
        self.assertEqual(brm.code_span("a``b.txt"), "```a``b.txt```")
        self.assertEqual(brm.code_span("`lead"), "`` `lead ``")
        self.assertEqual(brm.code_span(b"tab\there"), "`tab\there`")

    def test_fence_for(self):
        self.assertEqual(brm.fence_for("plain"), "```")
        self.assertEqual(brm.fence_for("a ``` b"), "````")
        self.assertEqual(brm.fence_for("x ````` y ```"), "``````")


class Description(unittest.TestCase):
    def test_short_and_empty(self):
        self.assertEqual(brm.description_section("hello\n"), "## Описание PR\n\nhello\n\n")
        self.assertIn("(описание пустое)", brm.description_section(""))
        self.assertIn("(описание пустое)", brm.description_section(b""))
        self.assertNotIn("обрезано", brm.description_section("x"))

    def test_multibyte_body_is_cut_on_character_boundary(self):
        for body in ("я" * 30000, "€" * 30000, "😀" * 30000, "a" + "я" * 30000):
            section = brm.description_section(body)      # must not raise
            shown = section.split("\n\n", 1)[1].rsplit("\n\n", 1)[0]
            self.assertIn("(описание обрезано до 20000 байт)", shown)
            kept = shown.split("\n\n(описание")[0]
            self.assertLessEqual(brm.blen(kept), 20000)
            self.assertTrue(body.startswith(kept))
            section.encode("utf-8")                      # valid UTF-8, no lone surrogates

    def test_huge_body_over_pipe_buffer(self):
        section = brm.description_section("x" * 1_000_000)
        self.assertLess(brm.blen(section), 20200)
        self.assertIn("обрезано", section)

    def test_invalid_bytes_do_not_crash(self):
        self.assertIn("\ufffd", brm.description_section(b"ok \xff\xfe bad"))

    def test_exactly_at_limit_is_not_marked(self):
        self.assertNotIn("обрезано", brm.description_section("a" * 20000))
        self.assertIn("обрезано", brm.description_section("a" * 20001))


class Blocks(unittest.TestCase):
    def test_empty_file_without_note(self):
        out = brm.block("a.txt", "")
        self.assertIn("(пустой файл)", out)
        self.assertNotIn("ОБРЕЗАНО", out)

    def test_empty_because_of_limit_is_not_called_empty(self):
        out = brm.block("a.txt", "", "ОБРЕЗАНО: 0 байт из 123")
        self.assertNotIn("(пустой файл)", out)
        self.assertIn("опущено из-за лимита", out)
        self.assertIn("ОБРЕЗАНО: 0 байт из 123", out)

    def test_block_fence_longer_than_content(self):
        out = brm.block("a.md", "x\n````\ny\n")
        self.assertIn("`````\nx\n````\ny\n`````\n", out)
        self.assertTrue(fenced_blocks_ok(out))

    def test_diff_block_uses_computed_fence(self):
        for ticks in (3, 4, 5, 9):
            diff = "+" + "`" * ticks + "\n+code\n+" + "`" * ticks + "\n"
            out = brm.diff_block(diff)
            self.assertTrue(out.startswith("`" * (ticks + 1) + "diff\n"), out[:20])
            self.assertTrue(fenced_blocks_ok(out), "ticks=%d" % ticks)
            self.assertTrue(out.endswith("`" * (ticks + 1) + "\n"))

    def test_diff_block_plain_and_empty(self):
        self.assertEqual(brm.diff_block("+a"), "```diff\n+a\n```\n")
        self.assertEqual(brm.diff_block(""), "```diff\n```\n")


class BudgetSearch(unittest.TestCase):
    def texts(self):
        return [("a.txt", "a" * 5000), ("b.txt", "ж" * 3000), ("c.txt", "line\n" * 800)]

    @staticmethod
    def evaluate(texts, choices):
        cost = sum(brm._variant_size(texts, i, *choices[i]) for i in range(len(texts)))
        shown = sum(brm._variant_shown(texts, i, *choices[i]) for i in range(len(texts)))
        return cost, shown

    def brute_force(self, texts, budget):
        """Best (most content shown) plan over ALL per-file variants, by exhaustive enumeration."""
        import itertools
        per_file = []
        for i, (_t, c) in enumerate(texts):
            opts = {(brm.FULL, None)}
            if c:
                opts.add((brm.ZERO, None))
            for cap in range(1, brm.blen(c)):
                kept = brm.cut(c, cap)
                if kept and brm.blen(kept) < brm.blen(c):
                    opts.add((brm.CUT, cap))
            per_file.append(sorted(opts, key=repr))
        best = None
        for combo in itertools.product(*per_file):
            cost, shown = self.evaluate(texts, combo)
            if cost <= budget and (best is None or shown > best):
                best = shown
        return best

    def test_matches_brute_force_optimum(self):
        rnd = random.Random(7)
        alphabet = ["a", "b", "я", "€", "😀", "`", "\n"]
        for _ in range(60):
            texts = [("f%d" % j, "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 9))))
                     for j in range(rnd.randint(0, 3))]
            full = sum(brm.blen(brm.block(t, c)) for t, c in texts)
            for budget in range(-40, full + 20, 11):
                choices, fits = brm.allocate(texts, budget)
                cost, shown = self.evaluate(texts, choices)
                optimum = self.brute_force(texts, budget)
                if optimum is None:
                    self.assertFalse(fits, (texts, budget))
                else:
                    self.assertTrue(fits, (texts, budget))
                    self.assertLessEqual(cost, budget, (texts, budget))
                    self.assertEqual(shown, optimum, (texts, budget))

    def test_non_monotonic_cost_short_and_long_files(self):
        # cap 0 -> 1 drops the 76-byte placeholder; cap == file length drops the "ОБРЕЗАНО" note
        short = "s" * 20
        long_ = "L" * 4000
        texts = [("short.txt", short), ("long.txt", long_)]
        costs = [sum(brm.blen(brm.variant_block(t, c, *( (brm.FULL, None) if brm.blen(c) <= cap else
                  ((brm.ZERO, None) if brm.cut(c, cap) == "" else (brm.CUT, cap))))) for t, c in texts)
                 for cap in range(0, 4)]
        self.assertGreater(costs[0], costs[1])          # the cost really is non-monotonic
        # budget that fits "short whole + long partly" but is below the cost at cap 0
        short_full = brm.blen(brm.block("short.txt", short))
        budget = short_full + 1500
        choices, fits = brm.allocate(texts, budget)
        self.assertTrue(fits)
        cost, _shown = self.evaluate(texts, choices)
        self.assertLessEqual(cost, budget)
        by_name = dict(zip([t for t, _c in texts], choices))
        self.assertEqual(by_name["short.txt"][0], brm.FULL)      # short file is not cut needlessly

    def test_short_file_kept_whole_while_long_file_is_cut(self):
        texts = [("a_short.txt", "a" * 300), ("z_long.txt", "z" * 100000)]
        budget = brm.blen(brm.block("a_short.txt", "a" * 300)) + 5000
        choices, fits = brm.allocate(texts, budget)
        self.assertTrue(fits)
        self.assertEqual(choices[0][0], brm.FULL)
        self.assertEqual(choices[1][0], brm.CUT)
        self.assertLessEqual(self.evaluate(texts, choices)[0], budget)

    def test_everything_fits(self):
        texts = self.texts()
        full = sum(brm.blen(brm.block(t, c)) for t, c in texts)
        choices, fits = brm.allocate(texts, full)
        self.assertTrue(fits)
        self.assertTrue(all(kind == brm.FULL for kind, _cap in choices))

    def test_negative_or_tiny_budget(self):
        for budget in (-1000, 0, 5):
            choices, fits = brm.allocate(self.texts(), budget)
            self.assertFalse(fits)
            self.assertEqual(len(choices), 3)

    def test_no_texts(self):
        self.assertEqual(brm.allocate([], -5), ([], False))
        self.assertEqual(brm.allocate([], 100), ([], True))


class BuildReview(unittest.TestCase):
    HEAD = "# head\n\n"
    BASE = "b" * 40
    HEADSHA = "c" * 40

    def build(self, diff, files, max_bytes=900000):
        return brm.build_review(self.HEAD, diff, self.BASE, self.HEADSHA, files, max_bytes)

    def test_everything_fits(self):
        review, stats = self.build("+x\n", [("b.txt", b"two\n"), ("a.txt", b"one\n")])
        self.assertFalse(stats["truncated"])
        self.assertNotIn("ВНИМАНИЕ", review)
        self.assertLess(review.index("### `a.txt`"), review.index("### `b.txt`"))   # sorted
        self.assertIn("```diff\n+x\n```", review)
        self.assertEqual(stats["bytes"], brm.blen(review))

    def test_empty_texts_and_oversized_diff_does_not_crash(self):
        # only binary files: texts is empty while the diff alone exceeds the limit
        diff = "+" + "x" * 200 + "\n"
        diff = diff * 1000
        review, stats = self.build(diff, [("img.png", b"\x89PNG\0\0")], max_bytes=30000)
        self.assertEqual(stats["n_text"], 0)
        self.assertEqual(stats["n_binary"], 1)
        self.assertTrue(stats["truncated"])
        self.assertIn("diff ОБРЕЗАН", review)
        self.assertIn("### `img.png`\n\nбинарный, не включён", review)

    def test_no_files_at_all(self):
        review, stats = self.build("", [], max_bytes=1000)
        self.assertEqual((stats["n_text"], stats["n_binary"]), (0, 0))
        self.assertIn("## Полный текст изменённых файлов", review)

    def test_binary_detection(self):
        files = [("nul.bin", b"ab\0cd"), ("latin1.txt", "é".encode("latin-1")), ("ok.txt", "é".encode())]
        review, stats = self.build("", files)
        self.assertEqual(stats["n_binary"], 2)
        self.assertEqual(stats["n_text"], 1)
        self.assertIn("### `nul.bin`\n\nбинарный, не включён", review)
        self.assertIn("### `latin1.txt`\n\nбинарный, не включён", review)
        self.assertIn("```\né\n```", review)

    def test_files_are_cut_to_fit_and_total_stays_within_limit(self):
        files = [("f%d.txt" % i, ("строка %d\n" % i).encode() * 4000) for i in range(5)]
        limit = 60000
        review, stats = self.build("+d\n", files, max_bytes=limit)
        self.assertTrue(stats["truncated"])
        self.assertLessEqual(brm.blen(review), limit)
        self.assertEqual(sum(1 for w in stats["warnings"] if w.startswith("файл")), 5)
        self.assertEqual(review.count("**ОБРЕЗАНО: "), 5)
        review.encode("utf-8")
        self.assertTrue(fenced_blocks_ok(review))

    def test_diff_is_cut_before_files_but_not_below_minimum(self):
        diff = "+" + "d" * 99 + "\n"
        diff *= 5000                                   # ~500 KB
        review, stats = self.build(diff, [("a.txt", b"small\n")], max_bytes=100000)
        self.assertTrue(any(w.startswith("diff обрезан") for w in stats["warnings"]))
        self.assertIn("```\nsmall\n```", review)       # the small file is intact
        self.assertNotIn("**ОБРЕЗАНО: ", review)
        self.assertLessEqual(brm.blen(review), 100000)

    def test_caps_zero_never_reports_empty_file_with_cut_note(self):
        files = [("a.txt", b"hello world\n" * 100), ("b.txt", b"")]
        review, stats = self.build("", files, max_bytes=1)   # nothing fits at all
        self.assertTrue(any(brm.OVER_LIMIT_MARK in w for w in stats["warnings"]))
        self.assertTrue(stats["over_limit"])
        a = review.split("### `a.txt`")[1].split("### `b.txt`")[0]
        # the shortest non-empty prefix (1 byte) is cheaper than the 76-byte "omitted" placeholder
        self.assertIn("ОБРЕЗАНО: 1 байт из 1200", a)
        self.assertNotIn("(пустой файл)", a)
        b = review.split("### `b.txt`")[1]
        self.assertIn("(пустой файл)", b)                    # genuinely empty file stays "empty"
        self.assertNotIn("ОБРЕЗАНО", b)

    def test_four_or_more_backticks_in_diff_and_files_keep_markdown_valid(self):
        diff = "+````\n+inner\n+````\n+`````\n"
        files = [("doc.md", b"text\n````\ncode\n````\n")]
        review, _stats = self.build(diff, files)
        self.assertTrue(fenced_blocks_ok(review))
        self.assertIn("``````diff\n", review)             # 6 > longest run of 5


    def test_fifty_plus_truncated_files_stay_within_limit(self):
        files = [("dir/file_%02d.txt" % i, ("строка %d\n" % i).encode() * (50 + i * 20)) for i in range(60)]
        for limit in (20000, 60000, 150000, 400000):
            review, stats = self.build("+d\n", files, max_bytes=limit)
            self.assertLessEqual(brm.blen(review), limit, "limit=%d" % limit)
            self.assertTrue(stats["truncated"])
            self.assertFalse(stats["over_limit"])

    def test_warnings_block_alone_cannot_exceed_limit(self):
        # long paths make each warning line long: 80 files
        files = [("каталог/" + "длинное_имя_" * 8 + "%02d.txt" % i, b"x" * 3000) for i in range(80)]
        # a limit large enough for the warnings themselves: must fit, with the warnings included
        review, stats = self.build("+d\n", files, max_bytes=120000)
        self.assertLessEqual(brm.blen(review), 120000)
        self.assertFalse(stats["over_limit"])
        # a limit smaller than the warnings block itself: cannot fit, but must say so explicitly
        review, stats = self.build("+d\n", files, max_bytes=30000)
        self.assertGreater(brm.blen(review), 30000)
        self.assertTrue(stats["over_limit"])
        self.assertTrue(any(brm.OVER_LIMIT_MARK in w for w in stats["warnings"]))

    def test_over_limit_is_reported_when_texts_empty(self):
        diff = ("+" + "x" * 99 + "\n") * 3000          # ~300 KB diff, MIN_DIFF keeps 20 KB of it
        review, stats = self.build(diff, [("img.png", b"\x89PNG\0")], max_bytes=5000)
        self.assertEqual(stats["n_text"], 0)
        self.assertTrue(stats["over_limit"])
        self.assertTrue(any(brm.OVER_LIMIT_MARK in w for w in stats["warnings"]))
        self.assertIn("## ВНИМАНИЕ", review)

    def test_over_limit_reported_when_head_alone_exceeds_limit(self):
        review, stats = brm.build_review("# " + "h" * 5000 + "\n", "", self.BASE, self.HEADSHA, [], 1000)
        self.assertTrue(stats["over_limit"])
        self.assertTrue(any(brm.OVER_LIMIT_MARK in w for w in stats["warnings"]))

    def test_no_over_limit_warning_when_it_fits(self):
        review, stats = self.build("+x\n", [("a.txt", b"one\n")])
        self.assertFalse(stats["over_limit"])
        self.assertNotIn(brm.OVER_LIMIT_MARK, review)


class PlanTargets(unittest.TestCase):
    def test_plain_remap_deleted_and_submodule(self):
        p = plan(("100644", b"M", "src/a.py"),
                 ("100755", b"A", ".github/workflows/ci.yml"),
                 ("100644", b"D", "old.txt"),
                 ("160000", b"M", "vendor/sub"))
        self.assertEqual([t for _m, _s, t, _src in p["files"]], [b"src/a.py", b"_github_workflows/ci.yml"])
        self.assertEqual(p["remap"], [(b".github/workflows/ci.yml", b"_github_workflows/ci.yml")])
        self.assertEqual(p["deleted"], [b"old.txt"])
        self.assertEqual(p["skipped"], [b"vendor/sub"])
        self.assertEqual(p["review_name"], "REVIEW.md")
        self.assertEqual(p["total_bytes"], 20)

    def test_workflow_collides_with_remapped_name(self):
        with self.assertRaises(brm.ReviewError) as cm:
            plan(("100644", b"A", ".github/workflows/x.yml"), ("100644", b"A", "_github_workflows/x.yml"))
        self.assertIn("collision", str(cm.exception))
        self.assertIn("x.yml", str(cm.exception))

    def test_collision_in_other_order(self):
        with self.assertRaises(brm.ReviewError):
            plan(("100644", b"A", "_github_workflows/x.yml"), ("100644", b"A", ".github/workflows/x.yml"))

    def test_file_and_directory_conflict(self):
        with self.assertRaises(brm.ReviewError):
            plan(("100644", b"A", ".github/workflows/a"), ("100644", b"A", "_github_workflows"))
        with self.assertRaises(brm.ReviewError):
            plan(("100644", b"A", "_github_workflows"), ("100644", b"A", ".github/workflows/a/b"))

    def test_review_md_is_renamed_when_taken(self):
        p = plan(("100644", b"A", "REVIEW.md"), pr=43)
        self.assertEqual(p["review_name"], "REVIEW-PR43.md")

    def test_review_md_directory_conflicts_trigger_rename(self):
        self.assertEqual(plan(("100644", b"A", "REVIEW.md/inner.txt"), pr=3)["review_name"], "REVIEW-PR3.md")

    def test_both_review_names_taken_fails(self):
        with self.assertRaises(brm.ReviewError) as cm:
            plan(("100644", b"A", "REVIEW.md"), ("100644", b"A", "REVIEW-PR7.md"), pr=7)
        self.assertIn("REVIEW-PR7.md", str(cm.exception))

    def test_other_pr_number_review_file_is_no_conflict(self):
        self.assertEqual(plan(("100644", b"A", "REVIEW-PR8.md"), pr=7)["review_name"], "REVIEW.md")

    def test_parse_raw_rejects_garbage(self):
        with self.assertRaises(brm.ReviewError):
            brm.parse_raw(b":100644 100644 aaa\0path\0")
        with self.assertRaises(brm.ReviewError):
            brm.parse_raw(b"nonsense\0path\0")
        with self.assertRaises(brm.ReviewError):
            brm.parse_raw(b"only-one-field\0")
        self.assertEqual(brm.parse_raw(b""), [])

    def test_non_ascii_and_odd_paths_survive(self):
        p = plan(("100644", b"A", "док/файл с пробелом.txt"), ("100644", b"A", "tab\there.txt"))
        self.assertEqual(p["files"][0][2], "док/файл с пробелом.txt".encode())
        self.assertEqual(p["files"][1][2], b"tab\there.txt")


def slurp(path, mode="r"):
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as fh:
        return fh.read()


def git(cwd, *args, **kw):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@e", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, **kw).stdout


class GitIntegration(unittest.TestCase):
    """Runs the real CLI (plan + render) against a throw-away repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = os.path.join(self.tmp.name, "repo")
        self.work = os.path.join(self.tmp.name, "work")
        os.makedirs(self.repo)
        os.makedirs(self.work)
        git(self.repo, "init", "-q", "-b", "main")

    def write(self, path, data):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)

    def commit(self, msg):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", msg)
        return git(self.repo, "rev-parse", "HEAD").decode().strip()

    def run_cli(self, *args, env=None):
        full_env = dict(os.environ)
        full_env.update(env or {})
        return subprocess.run([sys.executable, SCRIPT, *args], cwd=self.repo, env=full_env,
                              capture_output=True, text=True)

    def prepare(self, changes):
        self.write("keep.txt", b"keep\n")
        self.write("gone.txt", b"bye\n")
        base = self.commit("base")
        os.remove(os.path.join(self.repo, "gone.txt"))
        for path, data in changes.items():
            self.write(path, data)
        head = self.commit("head")
        rng = "%s...%s" % (base, head)
        rawdiff = git(self.repo, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=ADMT", rng)
        with open(os.path.join(self.work, "raw.bin"), "wb") as fh:
            fh.write(rawdiff)
        with open(os.path.join(self.work, "diff.txt"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", rng))
        with open(os.path.join(self.work, "review-head-a.md"), "w") as fh:
            fh.write("# Ревью\n\n")
        with open(os.path.join(self.work, "review-head-b.md"), "w") as fh:
            fh.write("## Изменённые файлы\n\n")
        return base, head

    def test_plan_and_render_end_to_end(self):
        base, head = self.prepare({
            ".github/workflows/ci.yml": b"name: ci\n",
            "doc.md": "text\n````\nx\n````\n".encode(),
            "data.bin": b"\x00\x01\x02",
            "empty.txt": b"",
            "рус.txt": "привет\n".encode(),
        })
        res = self.run_cli("plan", "--work", self.work, "--pr-number", "43")
        self.assertEqual(res.returncode, 0, res.stderr)
        env = dict(line.split("=", 1) for line in slurp(os.path.join(self.work, "plan.env")).split())
        self.assertEqual(env["review_name"], "REVIEW.md")
        self.assertEqual(env["n_files"], "5")
        self.assertEqual(env["n_deleted"], "1")
        self.assertEqual(slurp(os.path.join(self.work, "deleted.bin"), "rb"), b"gone.txt\0")
        self.assertEqual(slurp(os.path.join(self.work, "remap.bin"), "rb"),
                         b".github/workflows/ci.yml\0_github_workflows/ci.yml\0")
        # index-info is directly consumable by `git update-index --index-info -z`
        idx = os.path.join(self.tmp.name, "idx")
        with open(os.path.join(self.work, "index-info"), "rb") as fh:
            subprocess.run(["git", "update-index", "--add", "-z", "--index-info"], cwd=self.repo, stdin=fh,
                           env=dict(os.environ, GIT_INDEX_FILE=idx), check=True)
        listed = subprocess.run(["git", "ls-files", "--stage"], cwd=self.repo, capture_output=True, text=True,
                                env=dict(os.environ, GIT_INDEX_FILE=idx, GIT_CONFIG_GLOBAL=os.devnull)).stdout
        self.assertIn("_github_workflows/ci.yml", listed)
        self.assertNotIn(".github/workflows/ci.yml", listed)

        res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head,
                           "--max-bytes", "900000", env={"PR_BODY": "Описание " + "я" * 30000})
        self.assertEqual(res.returncode, 0, res.stderr)
        review = slurp(os.path.join(self.work, "review.md"))
        self.assertTrue(review.startswith("# Ревью\n\n## Описание PR\n\nОписание "))
        self.assertIn("(описание обрезано до 20000 байт)", review)
        self.assertIn("## Изменённые файлы", review)
        self.assertIn("### `_github_workflows/ci.yml`", review)
        self.assertIn("### `data.bin`\n\nбинарный, не включён", review)
        self.assertIn("### `empty.txt`\n\n(пустой файл)", review)
        self.assertIn("`````diff\n", review)             # diff contains a 4-backtick run -> 5-backtick fence
        self.assertTrue(fenced_blocks_ok(review))
        stats = slurp(os.path.join(self.work, "stats.env"))
        self.assertIn("truncated=false", stats)    # only the description was cut; it carries its own note
        self.assertIn("n_binary=1", stats)

    def test_render_reads_huge_description_from_event_file(self):
        base, head = self.prepare({"a.txt": b"x\n"})
        self.assertEqual(self.run_cli("plan", "--work", self.work, "--pr-number", "9").returncode, 0)
        event = os.path.join(self.tmp.name, "event.json")
        with open(event, "w", encoding="utf-8") as fh:
            json.dump({"pull_request": {"body": "я" * 65536}}, fh)   # 128 KiB: too big for one env var
        res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head,
                           "--event-file", event)
        self.assertEqual(res.returncode, 0, res.stderr)
        review = slurp(os.path.join(self.work, "review.md"))
        self.assertIn("(описание обрезано до 20000 байт)", review)
        # null body and missing pull_request
        for payload in ({"pull_request": {"body": None}}, {}):
            with open(event, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head,
                               "--event-file", event)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("(описание пустое)", slurp(os.path.join(self.work, "review.md")))

    def test_plan_fails_on_collision_with_clear_error(self):
        self.prepare({".github/workflows/x.yml": b"a\n", "_github_workflows/x.yml": b"b\n"})
        res = self.run_cli("plan", "--work", self.work, "--pr-number", "5")
        self.assertEqual(res.returncode, 1)
        self.assertIn("::error::path collision", res.stderr)

    def test_plan_review_name_when_review_md_changed(self):
        self.prepare({"REVIEW.md": b"mine\n"})
        res = self.run_cli("plan", "--work", self.work, "--pr-number", "5")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("review_name=REVIEW-PR5.md", slurp(os.path.join(self.work, "plan.env")))

    def pipeline(self, base, head):
        """plan -> files-section -> render, like the workflow does."""
        rng = "%s...%s" % (base, head)
        with open(os.path.join(self.work, "numstat.bin"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--numstat", "-z", "--no-renames", rng))
        self.assertEqual(self.run_cli("plan", "--work", self.work, "--pr-number", "8").returncode, 0)
        res = self.run_cli("files-section", "--work", self.work)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.work, "review-head-b.md"), "w", encoding="utf-8") as fh:
            fh.write(res.stdout)
        res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head)
        self.assertEqual(res.returncode, 0, res.stderr)
        return slurp(os.path.join(self.work, "review.md"))

    def test_deletions_only_pr(self):
        self.write("keep.txt", b"keep\n")
        self.write("gone1.txt", b"bye\n")
        self.write("gone2.txt", b"bye\n")
        base = self.commit("base")
        os.remove(os.path.join(self.repo, "gone1.txt"))
        os.remove(os.path.join(self.repo, "gone2.txt"))
        head = self.commit("delete")
        rng = "%s...%s" % (base, head)
        with open(os.path.join(self.work, "raw.bin"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=ADMT", rng))
        with open(os.path.join(self.work, "diff.txt"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", rng))
        with open(os.path.join(self.work, "review-head-a.md"), "w") as fh:
            fh.write("# Ревью\n\n")
        review = self.pipeline(base, head)
        self.assertIn("- `gone1.txt` — удалён (в ветку не включён)", review)
        self.assertIn("- `gone2.txt` — удалён (в ветку не включён)", review)
        self.assertIn("## Полный текст изменённых файлов", review)
        self.assertNotIn("### `gone1.txt`", review)

    def test_paths_with_tab_quote_backslash(self):
        odd = ["tab\there.txt", 'qu"ote.txt', "back\\slash.txt"]
        for name in odd:
            self.write(name, b"one\n")
        base = self.commit("base")
        for name in odd:
            self.write(name, b"one\ntwo\n")
        self.write("tab\tnew.txt", b"new\n")
        head = self.commit("change")
        rng = "%s...%s" % (base, head)
        with open(os.path.join(self.work, "raw.bin"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=ADMT", rng))
        with open(os.path.join(self.work, "diff.txt"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", rng))
        with open(os.path.join(self.work, "review-head-a.md"), "w") as fh:
            fh.write("# Ревью\n\n")
        review = self.pipeline(base, head)
        for name in odd:
            self.assertIn("- `%s` (+1 / -0)" % name, review)
            self.assertIn("### `%s`" % name, review)
        self.assertIn("- `tab\tnew.txt` (+1 / -0)", review)
        self.assertNotIn('"tab', review)                   # no git-style quoting leaked into the list

    def test_empty_event_file_argument_is_an_error(self):
        base, head = self.prepare({"a.txt": b"x\n"})
        self.assertEqual(self.run_cli("plan", "--work", self.work, "--pr-number", "9").returncode, 0)
        res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head,
                           "--event-file", "")
        self.assertEqual(res.returncode, 1)
        self.assertIn("--event-file was passed but is empty", res.stderr)
        res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head,
                           "--event-file", os.path.join(self.tmp.name, "missing.json"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("does not exist", res.stderr)
        # argument not passed at all: falls back to PR_BODY (documented behaviour)
        res = self.run_cli("render", "--work", self.work, "--base-sha", base, "--head-sha", head,
                           env={"PR_BODY": "из окружения"})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("из окружения", slurp(os.path.join(self.work, "review.md")))

    def _range_files(self, base, head):
        rng = "%s...%s" % (base, head)
        with open(os.path.join(self.work, "raw.bin"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--diff-filter=ADMT", rng))
        with open(os.path.join(self.work, "diff.txt"), "wb") as fh:
            fh.write(git(self.repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", rng))
        with open(os.path.join(self.work, "review-head-a.md"), "w") as fh:
            fh.write("# Ревью\n\n")

    def test_symlink_and_type_change_are_kept_as_symlinks(self):
        self.write("target.txt", b"TARGET CONTENT\n")
        self.write("becomes_link.txt", b"regular\n")
        base = self.commit("base")
        os.symlink("target.txt", os.path.join(self.repo, "new_link.txt"))
        os.remove(os.path.join(self.repo, "becomes_link.txt"))
        os.symlink("/nonexistent/elsewhere", os.path.join(self.repo, "becomes_link.txt"))
        head = self.commit("links")
        self._range_files(base, head)
        self.assertEqual(self.run_cli("plan", "--work", self.work, "--pr-number", "8").returncode, 0)
        info = slurp(os.path.join(self.work, "index-info"), "rb")
        self.assertIn(b"120000 ", info)
        self.assertEqual(info.count(b"120000 "), 2)           # new symlink and file -> symlink
        idx = os.path.join(self.tmp.name, "idx")
        with open(os.path.join(self.work, "index-info"), "rb") as fh:
            subprocess.run(["git", "update-index", "--add", "-z", "--index-info"], cwd=self.repo, stdin=fh,
                           env=dict(os.environ, GIT_INDEX_FILE=idx), check=True)
        tree = subprocess.run(["git", "write-tree"], cwd=self.repo, capture_output=True, check=True,
                              env=dict(os.environ, GIT_INDEX_FILE=idx)).stdout.decode().strip()
        listed = git(self.repo, "ls-tree", "-r", tree).decode()
        self.assertIn("120000 blob", listed)
        # the blob of a symlink is its target string, not the content of the target
        link_sha = [l.split()[2] for l in listed.splitlines() if l.endswith("\tnew_link.txt")][0]
        self.assertEqual(git(self.repo, "cat-file", "blob", link_sha), b"target.txt")
        review = self.pipeline(base, head)
        self.assertIn("### `new_link.txt`", review)
        self.assertIn("### `becomes_link.txt`", review)
        self.assertIn("\ntarget.txt\n", review)                  # shown as the link target
        self.assertNotIn("TARGET CONTENT", review)             # not dereferenced

    def test_newline_in_path_files_section(self):
        self.write("keep.txt", b"k\n")
        base = self.commit("base")
        self.write("line\nbreak.txt", b"x\n")
        head = self.commit("odd")
        self._range_files(base, head)
        review = self.pipeline(base, head)
        self.assertIn("line\nbreak.txt", review)


class CleanupScript(unittest.TestCase):
    SCRIPT_SH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "delete_review_branch.sh")

    def run_with_fake_gh(self, case):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake = os.path.join(tmp.name, "gh")
        bodies = {
            "ok": "echo '{}'; exit 0",
            "404": "echo 'gh: Not Found (HTTP 404)' >&2; exit 1",
            "422": "echo 'gh: Reference does not exist (HTTP 422)' >&2; exit 1",
            "422other": "echo 'gh: Validation Failed (HTTP 422)' >&2; exit 1",
            "403": "echo 'gh: Resource not accessible by integration (HTTP 403)' >&2; exit 1",
            "500": "echo 'gh: Server Error (HTTP 500)' >&2; exit 1",
            "network": "echo 'error connecting to api.github.com' >&2; exit 1",
        }
        with open(fake, "w") as fh:
            fh.write("#!/bin/bash\n" + bodies[case] + "\n")
        os.chmod(fake, 0o755)
        env = dict(os.environ, PATH=tmp.name + os.pathsep + os.environ["PATH"],
                   GITHUB_REPOSITORY="o/r", BRANCH="review-pr43")
        return subprocess.run(["bash", self.SCRIPT_SH], env=env, capture_output=True, text=True)

    def test_success(self):
        res = self.run_with_fake_gh("ok")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Deleted review-pr43", res.stdout)

    def test_missing_branch_is_ignored(self):
        for case in ("404", "422"):
            res = self.run_with_fake_gh(case)
            self.assertEqual(res.returncode, 0, case + res.stderr)
            self.assertIn("No review-pr43 to delete", res.stdout)

    def test_other_errors_fail(self):
        for case in ("403", "500", "network", "422other"):
            res = self.run_with_fake_gh(case)
            self.assertEqual(res.returncode, 1, case)
            self.assertIn("::error::Failed to delete review-pr43", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
