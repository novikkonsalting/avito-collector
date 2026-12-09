#!/usr/bin/env python3
"""Helper for .github/workflows/review-branch.yml (stdlib only).

Two sub-commands, both run by the workflow from the checked-out PR head:

  plan    parse `git diff --raw -z` output, map changed paths to their place in the review
          branch (.github/workflows/* -> _github_workflows/*), refuse path collisions and write
          the git index-info / bookkeeping files into the work dir.
  render  build REVIEW.md (header, PR description, diff, full text of changed files) with a size
          cap and explicit truncation notes.

The functions are importable so that test_build_review_md.py can exercise them directly.
"""
import argparse
import bisect
import json
import os
import re
import subprocess
import sys

WORKFLOWS_PREFIX = b".github/workflows/"
REMAP_PREFIX = b"_github_workflows/"
GITLINK_MODE = b"160000"

BODY_CAP = 20000   # PR description is cut to this many bytes
MIN_DIFF = 20000   # the diff is never cut below this, files are cut instead


class ReviewError(Exception):
    """A condition the workflow must fail on (never swallowed)."""


# ----------------------------------------------------------------------------------------------
# text helpers
# ----------------------------------------------------------------------------------------------

def blen(text):
    return len(text.encode("utf-8"))


def cut(text, cap):
    """Cut to at most `cap` UTF-8 bytes without ever splitting a character. cap <= 0 gives ""."""
    if cap <= 0:
        return ""
    return text.encode("utf-8")[:cap].decode("utf-8", "ignore")


def fence_for(text):
    longest = max((len(m) for m in re.findall("`+", text)), default=0)
    return "`" * max(3, longest + 1)


def block(target, text, note=None):
    """Markdown block for one file. `note` is set when the content was cut by the size limit."""
    fence = fence_for(text)
    if text == "":
        if note:
            # Empty only because of the limit: never present it as a genuinely empty file.
            body = "(содержимое опущено из-за лимита размера)\n"
        else:
            body = "(пустой файл)\n"
        fence_open = fence_close = ""
    else:
        body = text if text.endswith("\n") else text + "\n"
        fence_open, fence_close = fence + "\n", fence + "\n"
    out = "### %s\n\n%s%s%s" % (code_span(target), fence_open, body, fence_close)
    if note:
        out += "\n**%s**\n" % note
    return out + "\n"


def diff_block(text):
    fence = fence_for(text)
    body = text if (text == "" or text.endswith("\n")) else text + "\n"
    return fence + "diff\n" + body + fence + "\n"


def diff_cut_note(kept, full):
    return ("\n**ВНИМАНИЕ: diff ОБРЕЗАН (%d из %d байт) из-за лимита размера. "
            "Полный текст изменённых файлов ниже, читай его.**\n" % (blen(kept), blen(full)))


def description_section(body):
    """PR description, cut to BODY_CAP bytes on a character boundary."""
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    body = body.replace("\r\n", "\n")
    shown = cut(body, BODY_CAP).rstrip("\n")
    if shown.strip() == "":
        shown = "(описание пустое)"
    if blen(body) > BODY_CAP:
        shown += "\n\n(описание обрезано до %d байт)" % BODY_CAP
    return "## Описание PR\n\n%s\n\n" % shown


FULL, CUT, ZERO = "full", "cut", "zero"

CUT_LABEL = "ОБРЕЗАНО: %d байт из %d"


def _cut_note(kept, content):
    return CUT_LABEL % (blen(kept), blen(content))


def variant_block(target, content, kind, cap=None):
    """Markdown for one file in one of three variants:
    FULL: whole file; CUT: cut to `cap` bytes but not empty; ZERO: nothing of a non-empty file
    is shown (placeholder text + note)."""
    if kind == FULL:
        return block(target, content)
    if kind == ZERO:
        return block(target, "", _cut_note("", content))
    kept = cut(content, cap)
    if kept == "":
        raise ValueError("CUT variant with empty result")
    return block(target, kept, _cut_note(kept, content))


def first_char_bytes(text):
    return len(text[0].encode("utf-8")) if text else 0


def min_shown_bytes(content):
    """Smallest non-empty prefix of `content` that cut() can return: its first character."""
    return first_char_bytes(content)


class _FileModel:
    """Byte-exact model of the rendered block of one file, so that allocate() never builds strings.

    Everything is indexed by *cuts*: a cut c means "the first c characters of the file". For every
    cut the model knows the UTF-8 byte length of the prefix, the longest backtick run inside it and
    whether it ends with a newline, which is all that block() depends on."""

    def __init__(self, target, content):
        self.target = target
        self.content = content
        self.heading = blen("### %s\n\n" % code_span(target))
        n = len(content)
        cum = [0] * (n + 1)
        ticks = [0] * (n + 1)
        run = 0
        best = 0
        for i, ch in enumerate(content):
            cum[i + 1] = cum[i] + len(ch.encode("utf-8"))
            if ch == "`":
                run += 1
                if run > best:
                    best = run
            else:
                run = 0
            ticks[i + 1] = best
        self.cum = cum
        self.ticks = ticks
        self.ends_nl = [False] * (n + 1)
        for i in range(1, n + 1):
            self.ends_nl[i] = content[i - 1] == "\n"
        self.total = cum[n]
        self.empty = content == ""
        self._full_size = blen(block(target, content))
        self._zero_size = blen(block(target, "", _cut_note("", content))) if not self.empty else None

    def cut_for_cap(self, cap):
        """Largest cut c with cum[c] <= cap (cap >= 0)."""
        return bisect.bisect_right(self.cum, max(cap, 0)) - 1

    def _cut_block_size(self, c):
        kept = self.cum[c]
        fence = max(3, self.ticks[c] + 1)
        size = self.heading + 2 * (fence + 1) + kept + (0 if self.ends_nl[c] else 1)
        size += blen("\n**%s**\n" % (CUT_LABEL % (kept, self.total)))
        return size + 1                                   # trailing "\n" of block()

    def variant_size(self, kind, cap=None):
        if kind == FULL:
            return self._full_size
        if kind == ZERO:
            return self._zero_size
        c = self.cut_for_cap(cap)
        if c == 0:
            raise ValueError("CUT variant with empty result")
        return self._cut_block_size(c)

    def variant_shown(self, kind, cap=None):
        if kind == FULL:
            return self.total
        if kind == CUT:
            return self.cum[self.cut_for_cap(cap)]
        return 0


def _models(texts):
    return [_FileModel(t, c) for t, c in texts]


def _variant_size(texts, i, kind, cap=None):
    return blen(variant_block(texts[i][0], texts[i][1], kind, cap))


def _variant_shown(texts, i, kind, cap=None):
    content = texts[i][1]
    if kind == FULL:
        return blen(content)
    if kind == CUT:
        return blen(cut(content, cap))
    return 0


def _cheapest_variant(texts, i):
    """Variant of file i with the smallest block: FULL, ZERO, or the shortest non-empty CUT."""
    content = texts[i][1]
    opts = [(FULL, None)]
    if content != "":
        opts.append((ZERO, None))
        # shortest non-empty prefix: the shortest prefix of characters whose bytes are >= 1
        total = 0
        for ch in content:
            total += len(ch.encode("utf-8"))
            if total < blen(content):
                opts.append((CUT, total))
            break
    return min(opts, key=lambda kc: _variant_size(texts, i, *kc))


def _shared_cap_options(texts, big):
    """All shared caps for the files `big` that can matter.

    The cost of the blocks of `big` as a function of the cap only changes its behaviour at
    breakpoints: the cap where a file's prefix stops being empty (its first character) and the cap
    where a file stops being cut (its byte length). Between two consecutive breakpoints the cost is
    non-decreasing (kept bytes, fences and the digits in the notes only grow). So we test every
    breakpoint and, inside every interval between breakpoints, run a binary search for the largest
    feasible cap. Returns a sorted list of caps (None = no cap, everything FULL)."""
    if not big:
        return [None]
    points = {0}
    for i in big:
        content = texts[i][1]
        points.add(min_shown_bytes(content))
        points.add(blen(content))
    return sorted(points)


def _largest_feasible_in_interval(cost_of, lo, hi, budget):
    """Largest cap in [lo, hi] with cost_of(cap) <= budget, assuming cost_of is non-decreasing there."""
    if lo > hi or cost_of(lo) > budget:
        return None
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if cost_of(mid) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return lo


def allocate(texts, budget):
    """Decide how each text file is shown so that the total size of the file blocks is <= `budget`
    whenever that is possible, keeping as much content as possible.

    Each file ends in one of three variants: FULL (whole), CUT (non-empty prefix) or ZERO (nothing of
    a non-empty file shown, explicit placeholder). Why not one global cap found by one binary search:
    the size of a block as a function of the cap is NOT monotonic. At cap = 0 a non-empty file is
    shown as the 76-byte placeholder (ZERO); a small non-empty prefix (CUT) is smaller; and when the
    cap reaches the file length the "**ОБРЕЗАНО**" note disappears, so FULL is smaller than a CUT of
    almost the same length. A plain binary search can skip a feasible larger cap.

    Approach (iterative, smallest files first, as suggested by the reviewer):
      * Files are ordered by size. For every split k = 0..n: the k smallest files are FULL (`small`),
        the other files (`big`) share one prefix limit that is applied only to them, so short files
        are never cut because of long ones.
      * The shared limit is a number of *characters* c (prefix = first c characters). Between the
        cut where a prefix stops being empty and the cut where a file becomes whole, the block size of
        every file is non-decreasing in c (kept bytes, fences and digits in the note only grow).
        So all "breakpoints" (0, the first character of each file, the length of each file) are
        evaluated explicitly and, inside every interval between consecutive breakpoints, a binary
        search finds the largest feasible c.
      * Among all splits whose plan fits the budget, keep the plan that shows the most content
        bytes; ties go to the plan with more FULL files.
    Every candidate is checked against the budget, so the result fits whenever any candidate does.
    If nothing fits, the cheapest plan found is returned with fits=False and the caller adds an
    explicit over-limit warning.

    Returns (choices, fits); choices[i] = (kind, cap) where cap is a *byte* cap for CUT.
    """
    n = len(texts)
    models = _models(texts)
    order = sorted(range(n), key=lambda i: (models[i].total, texts[i][0], i))

    def evaluate(choices):
        cost = sum(models[i].variant_size(*choices[i]) for i in range(n))
        shown = sum(models[i].variant_shown(*choices[i]) for i in range(n))
        n_full = sum(1 for kind, _cap in choices if kind == FULL)
        return cost, shown, n_full

    def cheapest_variant(i):
        m = models[i]
        opts = [(FULL, None)]
        if not m.empty:
            opts.append((ZERO, None))
            if 0 < m.cum[1] < m.total:
                opts.append((CUT, m.cum[1]))
        return min(opts, key=lambda kc: m.variant_size(*kc))

    best = None          # ((shown, n_full), choices) among plans that fit
    cheapest = None      # (cost, choices) overall
    for k in range(n + 1):
        small, big = order[:k], order[k:]
        base = [None] * n
        for i in small:
            base[i] = (FULL, None)

        def make(c, base=base, big=big):
            """c = shared prefix length in characters for `big`; None = no limit (all FULL)."""
            choices = list(base)
            for i in big:
                m = models[i]
                nchars = len(m.content)
                if c is None or nchars <= c:
                    choices[i] = (FULL, None)
                elif c == 0:
                    choices[i] = (ZERO, None)
                else:
                    choices[i] = (CUT, m.cum[c])
            return choices

        def cost_of(c, make=make):
            return evaluate(make(c))[0]

        points = {0}
        for i in big:
            points.add(1)
            points.add(len(models[i].content))
        points = sorted(points)
        cuts = set(points)
        for lo_b, hi_b in zip(points, points[1:]):
            found = _largest_feasible_in_interval(cost_of, lo_b + 1, hi_b - 1, budget)
            if found is not None:
                cuts.add(found)
        candidates = [make(c) for c in sorted(cuts)]
        candidates.append(make(None))
        fallback = list(base)
        for i in big:
            fallback[i] = cheapest_variant(i)
        candidates.append(fallback)

        for choices in candidates:
            cost, shown, n_full = evaluate(choices)
            if cheapest is None or cost < cheapest[0]:
                cheapest = (cost, choices)
            if cost <= budget:
                key = (shown, n_full)
                if best is None or key > best[0]:
                    best = (key, choices)
    if best is not None:
        return best[1], True
    return cheapest[1], False


def split_files(files):
    """files: iterable of (target, bytes) -> (sorted text files as (target, str), sorted binary targets)."""
    texts, binaries = [], []
    for target, data in files:
        try:
            if b"\0" in data:
                raise ValueError("binary")
            texts.append((target, data.decode("utf-8")))
        except (ValueError, UnicodeDecodeError):
            binaries.append(target)
    texts.sort(key=lambda t: t[0])
    binaries.sort()
    return texts, binaries


WARN_HEADING = "\n## ВНИМАНИЕ: часть содержимого обрезана\n\n"
OVER_LIMIT_MARK = "превышает лимит"


def render_warnings(warnings):
    if not warnings:
        return ""
    return WARN_HEADING + "".join("- %s\n" % w for w in warnings)


def warnings_reserve(texts, binaries, diff, max_bytes):
    """Upper bound, in bytes, of the warnings block for ANY outcome of the truncation logic.

    Every text file contributes at most one "файл ... обрезан" line, the diff at most one line and
    the over-limit check at most one line. Numbers are bounded by the full sizes, so the bound does
    not depend on what is actually cut. Reserving this much (instead of a fixed constant) means the
    warnings block can never push REVIEW.md over max_bytes by itself."""
    lines = []
    if diff:
        lines.append("diff обрезан: %d байт из %d" % (blen(diff), blen(diff)))
    for t, c in texts:
        lines.append("файл %s обрезан: %d байт из %d" % (code_span(t), blen(c), blen(c)))
    lines.append(over_limit_text(10 ** 15, max_bytes))
    return blen(render_warnings(lines))


def over_limit_text(size, max_bytes):
    return ("REVIEW.md (%d байт) %s %d байт: служебные блоки и минимальный diff не помещаются, "
            "содержимое сокращено насколько возможно" % (size, OVER_LIMIT_MARK, max_bytes))


def code_span(path):
    """Inline-code span for a path, safe for paths containing backticks, leading/trailing spaces."""
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    longest = max((len(m) for m in re.findall("`+", path)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if (path.startswith("`") or path.endswith("`") or
                  (path.startswith(" ") and path.endswith(" ") and path.strip(" ") != "")) else ""
    return fence + pad + path + pad + fence


def build_review(head, diff, base_sha, head_sha, files, max_bytes):
    """Assemble REVIEW.md. Returns (review_text, stats dict). Pure function.

    Layout: head (title, instructions, PR description, changed-file list) | warnings | diff |
    full text of changed files. Size limit: REVIEW.md <= max_bytes whenever the fixed parts allow.
    The warnings block is reserved by an upper bound (warnings_reserve), the diff is never cut below
    MIN_DIFF, and file contents are allocated by allocate(). If the result is still over the limit
    (e.g. no text files and the diff is at MIN_DIFF), an explicit over-limit warning is added."""
    diff_head = "\n## Diff относительно базы (`%s...%s`)\n\n" % (base_sha[:7], head_sha[:7])
    files_head = "\n## Полный текст изменённых файлов\n\n"

    texts, binaries = split_files(files)
    binary_blocks = "".join("### %s\n\nбинарный, не включён\n\n" % code_span(t) for t in binaries)
    base_fixed = blen(head) + blen(diff_head) + blen(files_head) + blen(binary_blocks)
    files_full = sum(blen(block(t, c)) for t, c in texts)

    # 1) Does everything fit with no truncation at all? Then no warnings block is needed.
    if base_fixed + blen(diff_block(diff)) + files_full <= max_bytes:
        review = head + diff_head + diff_block(diff) + files_head + \
            "".join(block(t, c) for t, c in texts) + binary_blocks
        return review, {"truncated": False, "n_binary": len(binaries), "n_text": len(texts),
                        "warnings": [], "bytes": blen(review), "over_limit": False}

    # 2) Something must be cut: reserve room for the largest possible warnings block.
    fixed = base_fixed + warnings_reserve(texts, binaries, diff, max_bytes)
    warnings = []
    diff_text = diff
    diff_note = ""
    if fixed + blen(diff_block(diff)) + files_full > max_bytes:
        # the fence lines and the truncation note are part of what the diff block costs
        overhead = blen(diff_block("")) + 2 * len(fence_for(diff)) + blen(diff_cut_note(diff, diff))
        diff_budget = max(MIN_DIFF, max_bytes - fixed - files_full - overhead)
        if blen(diff) > diff_budget:
            diff_text = cut(diff, diff_budget)
            diff_note = diff_cut_note(diff_text, diff)
            warnings.append("diff обрезан: %d байт из %d" % (blen(diff_text), blen(diff)))

    diff_part = diff_block(diff_text) + diff_note
    files_budget = max_bytes - fixed - blen(diff_part)   # may be negative
    choices, fits = allocate(texts, files_budget)
    parts = []
    for i, (t, c) in enumerate(texts):
        kind, cap = choices[i]
        parts.append(variant_block(t, c, kind, cap))
        if kind != FULL:
            kept = "" if kind == ZERO else cut(c, cap)
            warnings.append("файл %s обрезан: %d байт из %d" % (code_span(t), blen(kept), blen(c)))
    files_part = "".join(parts) + binary_blocks

    def assemble(warns):
        return head + render_warnings(warns) + diff_head + diff_part + files_head + files_part

    review = assemble(warnings)
    # 3) Independent final check, whatever the reason (no text files, diff at MIN_DIFF, ...).
    if blen(review) > max_bytes:
        warnings.append(over_limit_text(blen(review), max_bytes))
        review = assemble(warnings)
    stats = {"truncated": bool(warnings), "n_binary": len(binaries), "n_text": len(texts),
             "warnings": warnings, "bytes": blen(review), "over_limit": blen(review) > max_bytes}
    return review, stats


# ----------------------------------------------------------------------------------------------
# path planning
# ----------------------------------------------------------------------------------------------

def parse_raw(raw):
    """Parse `git diff --raw -z --no-abbrev --no-renames` output into
    [(new_mode, new_sha, status, path)] (all bytes)."""
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise ReviewError("unexpected git diff --raw -z output: odd number of fields")
    entries = []
    for i in range(0, len(fields), 2):
        meta, path = fields[i], fields[i + 1]
        if not meta.startswith(b":"):
            raise ReviewError("unexpected git diff --raw -z record: %r" % meta[:60])
        parts = meta[1:].split()
        if len(parts) != 5:
            raise ReviewError("unexpected git diff --raw -z record: %r" % meta[:60])
        _old_mode, new_mode, _old_sha, new_sha, status = parts
        entries.append((new_mode, new_sha, status, path))
    return entries


def map_target(path):
    """Path of a changed file inside the review branch."""
    if path.startswith(WORKFLOWS_PREFIX):
        # GITHUB_TOKEN cannot push workflow files, so they are shipped under another path.
        return REMAP_PREFIX + path[len(WORKFLOWS_PREFIX):]
    return path


def _ancestors(path):
    parts = path.split(b"/")
    return [b"/".join(parts[:i]) for i in range(1, len(parts))]


def _conflicts(path, taken):
    """Why `path` cannot be added next to the already taken paths, or None."""
    if path in taken:
        return "same path as %s" % taken[path].decode("utf-8", "replace")
    for anc in _ancestors(path):
        if anc in taken:
            return "its parent directory %s is a file" % anc.decode("utf-8", "replace")
    prefix = path + b"/"
    for other in taken:
        if other.startswith(prefix):
            return "it is a directory containing %s" % other.decode("utf-8", "replace")
    return None


def plan_targets(entries, pr_number, size_of):
    """Decide the content of the review branch. Raises ReviewError on any path collision.

    Returns dict: files [(mode, sha, target, source)], deleted, skipped, remap [(path, target)],
    review_name (str), total_bytes.
    """
    taken = {}      # target -> source path
    files, deleted, skipped, remap = [], [], [], []
    total = 0
    for new_mode, new_sha, status, path in entries:
        if status == b"D":
            deleted.append(path)
            continue
        if new_mode == GITLINK_MODE:
            skipped.append(path)
            continue
        target = map_target(path)
        if target != path:
            remap.append((path, target))
        why = _conflicts(target, taken)
        if why:
            raise ReviewError(
                "path collision in the review branch: %r is stored as %r, which is not available (%s); "
                "refusing to silently overwrite one of the files"
                % (path.decode("utf-8", "replace"), target.decode("utf-8", "replace"), why))
        taken[target] = path
        files.append((new_mode, new_sha, target, path))
        total += size_of(new_sha.decode("ascii"))

    review_name = b"REVIEW.md"
    if _conflicts(review_name, taken):
        review_name = b"REVIEW-PR%d.md" % pr_number
        why = _conflicts(review_name, taken)
        if why:
            raise ReviewError("cannot place the review file: neither REVIEW.md nor %s is free (%s)"
                              % (review_name.decode(), why))
    return {"files": files, "deleted": deleted, "skipped": skipped, "remap": remap,
            "review_name": review_name.decode(), "total_bytes": total}


def write_plan(work, plan):
    def write(name, data):
        with open(os.path.join(work, name), "wb") as fh:
            fh.write(data)

    write("index-info", b"".join(b"%s %s\t%s\0" % (m, s, t) for m, s, t, _src in plan["files"]))
    write("files.bin", b"".join(b"%s\t%s\t%s\0" % (m, s, t) for m, s, t, _src in plan["files"]))
    # NUL-separated: a path may itself contain a newline.
    write("deleted.bin", b"".join(p + b"\0" for p in plan["deleted"]))
    write("skipped.bin", b"".join(p + b"\0" for p in plan["skipped"]))
    write("remap.bin", b"".join(p + b"\0" + t + b"\0" for p, t in plan["remap"]))
    write("plan.env", ("review_name=%s\nn_files=%d\ntotal_bytes=%d\nn_deleted=%d\n" % (
        plan["review_name"], len(plan["files"]), plan["total_bytes"], len(plan["deleted"]))).encode())


def _nul_list(data):
    items = data.split(b"\0")
    if items and items[-1] == b"":
        items.pop()
    return items


def parse_numstat(data):
    """Parse `git diff --numstat -z --no-renames` output into [(adds, dels, path)] (bytes).

    Record: "<adds>\\t<dels>\\t<path>\\0". Paths are never quoted in -z output. With renames enabled
    (not used here) the path field is empty and two NUL-terminated paths follow; that form is
    rejected so that a renamed file can never be silently mis-attributed."""
    fields = data.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    out = []
    for rec in fields:
        parts = rec.split(b"\t", 2)
        if len(parts) != 3 or parts[2] == b"":
            raise ReviewError("unexpected git diff --numstat -z record: %r" % rec[:80])
        adds, dels, path = parts
        for n in (adds, dels):
            if n != b"-" and not n.isdigit():
                raise ReviewError("unexpected git diff --numstat -z counts: %r" % rec[:80])
        out.append((adds, dels, path))
    return out


def files_section(numstat, deleted, remap, skipped):
    """The "Изменённые файлы" section. deleted/skipped: lists of paths; remap: [(path, target)]."""
    deleted = set(deleted)
    lines = ["## Изменённые файлы\n\n"]
    for adds, dels, path in numstat:
        span = code_span(path)
        if path in deleted:
            lines.append("- %s — удалён (в ветку не включён)\n" % span)
        elif adds == b"-":
            lines.append("- %s (бинарный файл)\n" % span)
        else:
            lines.append("- %s (+%s / -%s)\n" % (span, adds.decode(), dels.decode()))
    if remap:
        lines.append("\nФайлы workflow лежат под другим путём (токен Actions не может выкладывать "
                     ".github/workflows):\n\n")
        for path, target in remap:
            lines.append("- %s -> %s\n" % (code_span(path), code_span(target)))
    if skipped:
        lines.append("\nПропущены подмодули (только в diff):\n\n")
        for path in skipped:
            lines.append("- %s\n" % code_span(path))
    return "".join(lines)


def cmd_files_section(args):
    work = args.work
    numstat = parse_numstat(_read(work, "numstat.bin"))
    remap_items = _nul_list(_read(work, "remap.bin"))
    if len(remap_items) % 2:
        raise ReviewError("unexpected remap.bin")
    remap = list(zip(remap_items[0::2], remap_items[1::2]))
    text = files_section(numstat, _nul_list(_read(work, "deleted.bin")), remap,
                         _nul_list(_read(work, "skipped.bin")))
    sys.stdout.buffer.write(text.encode("utf-8"))


# ----------------------------------------------------------------------------------------------
# git access and CLI
# ----------------------------------------------------------------------------------------------

def git_blob_size(sha):
    out = subprocess.run(["git", "cat-file", "-s", sha], capture_output=True, check=True).stdout
    return int(out.strip())


def git_blob(sha):
    return subprocess.run(["git", "cat-file", "blob", sha], capture_output=True, check=True).stdout


def cmd_plan(args):
    with open(os.path.join(args.work, "raw.bin"), "rb") as fh:
        entries = parse_raw(fh.read())
    plan = plan_targets(entries, args.pr_number, git_blob_size)
    write_plan(args.work, plan)
    print("plan: %d files, %d deleted, %d skipped submodules, review file %s" % (
        len(plan["files"]), len(plan["deleted"]), len(plan["skipped"]), plan["review_name"]))


def _read(work, name):
    with open(os.path.join(work, name), "rb") as fh:
        return fh.read()


def pr_body_from(event_file):
    """PR description from the Actions event payload (a file, so it is not limited by the ~128 KiB
    size of a single environment variable). Falls back to the PR_BODY environment variable."""
    if event_file is not None:
        # An explicitly passed but empty path (e.g. unset GITHUB_EVENT_PATH) is an error, never
        # silently replaced by an empty description.
        if event_file.strip() == "":
            raise ReviewError("--event-file was passed but is empty; the PR description cannot be read")
        if not os.path.isfile(event_file):
            raise ReviewError("--event-file %r does not exist or is not a file" % event_file)
        with open(event_file, "rb") as fh:
            payload = json.load(fh)
        return (payload.get("pull_request") or {}).get("body") or ""
    return os.environb.get(b"PR_BODY", b"")


def cmd_render(args):
    work = args.work
    head = (_read(work, "review-head-a.md").decode("utf-8")
            + description_section(pr_body_from(args.event_file))
            + _read(work, "review-head-b.md").decode("utf-8"))
    diff = _read(work, "diff.txt").decode("utf-8", "replace")
    files = []
    for rec in _read(work, "files.bin").split(b"\0"):
        if not rec:
            continue
        _mode, sha, target = rec.decode("utf-8", "replace").split("\t", 2)
        files.append((target, git_blob(sha)))
    review, stats = build_review(head, diff, args.base_sha, args.head_sha, files, args.max_bytes)
    with open(os.path.join(work, "review.md"), "w", encoding="utf-8") as fh:
        fh.write(review)
    with open(os.path.join(work, "stats.env"), "w") as fh:
        fh.write("truncated=%s\nn_binary=%d\nn_text=%d\n" % (
            "true" if stats["truncated"] else "false", stats["n_binary"], stats["n_text"]))
    print("REVIEW.md: %d bytes, text files %d, binary %d, warnings %d" % (
        stats["bytes"], stats["n_text"], stats["n_binary"], len(stats["warnings"])))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--work", required=True)
    p.add_argument("--pr-number", type=int, required=True)
    p.set_defaults(func=cmd_plan)
    f = sub.add_parser("files-section")
    f.add_argument("--work", required=True)
    f.set_defaults(func=cmd_files_section)
    r = sub.add_parser("render")
    r.add_argument("--work", required=True)
    r.add_argument("--base-sha", required=True)
    r.add_argument("--head-sha", required=True)
    r.add_argument("--max-bytes", type=int, default=900000)
    r.add_argument("--event-file", default=None,
                   help="GitHub event payload (GITHUB_EVENT_PATH) to read the PR description from; "
                        "default: PR_BODY environment variable")
    r.set_defaults(func=cmd_render)
    args = ap.parse_args(argv)
    try:
        args.func(args)
    except ReviewError as exc:
        print("::error::%s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
