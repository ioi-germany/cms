#!/usr/bin/env python3

# Contest Management System - http://cms-dev.github.io/
# Copyright © 2026 Luca Versari <veluca93@gmail.com>
# Copyright © 2026 Tobias Lenz <t_lenz94@web.de>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Script to automate testing of solutions via CMS API.

The script expects a JSON file containing a list of solution checks.
Such a file can be generated with `cmsGerMakeTask`.
"""

import argparse
import json
import logging
import os
import re
import sys
import time
from typing import Any
from enum import Enum
from dataclasses import dataclass, field

import requests

from cms.grading import format_status_text
from cmscontrib.gerpythonformat.Messenger import print_msg, print_block, \
    header, red, green, gray, yellow, blue, lightgreen, orange, purple, bold, \
    box, side_by_side, pad_left, add_line_breaks, \
    remaining_line_length, indent, IndentManager

logger = logging.getLogger(__name__)


class RedAlertFormatter(logging.Formatter):
    RED = "\x1b[31;1m"
    YELLOW = "\x1b[33;1m"
    RSET = "\x1b[0m"

    BASE_FORMAT = "%(levelname)8s %(message)s"

    RED_FORMAT = RED + "%(levelname)8s" + RSET + " %(message)s"

    YELLOW_FORMAT = YELLOW + "%(levelname)8s" + RSET + " %(message)s"

    FORMATS = {
        logging.DEBUG: BASE_FORMAT,
        logging.INFO: BASE_FORMAT,
        logging.WARNING: YELLOW_FORMAT,
        logging.ERROR: RED_FORMAT,
        logging.CRITICAL: RED_FORMAT,
    }

    def format(self, record):
        log_fmt = self.FORMATS.get(record.levelno, self.BASE_FORMAT)
        formatter = logging.Formatter(log_fmt)
        return formatter.format(record)


class Relevance(Enum):
    essential = "Essential"
    probably_useful = "Probably useful"
    to_inspect = "To inspect"
    probably_useless = "Probably useless"
    useless = "Useless"
    strong_sample = "Strong sample testcase"

RELEVANCE_DESCRIPTIONS = {
    Relevance.essential: (
        "E",
        "Removing this testcase would change the score of at least one unit test.",
    ),
    Relevance.probably_useful: (
        "P+",
        "This testcase is useful, but not essential from what I can tell (that's great!)",
    ),
    Relevance.to_inspect: (
        "I",
        "This testcase gives a very similar score as some other testcases for every "
        + "unit test; you might want to have a closer look whether you need it.",
    ),
    Relevance.probably_useless: (
        "P?",
        "This testcases is probably useless as there are other testcases which are at least as "
        + "strong across all unit tests (i.e. which always produce scores which are lower or at least "
        + "close to the score of this testcase)",
    ),
    Relevance.useless: (
        "U",
        "This testcase is useless, i.e. removing it does not even come close to "
        + "affecting scoring (for example because every unit test succeeds on them)",
    ),
    Relevance.strong_sample: (
        "!",
        "This sample testcase is relevant for scoring—that's... kind of disturbing to be honest.",
    ),
}


@dataclass
class TestcaseRelevance:
    relevance: Relevance
    sample: bool
    essential_for: list[str] = field(default_factory=list)
    strictly_dominated_by: list[str] = field(default_factory=list)
    similar_to: list[str] = field(default_factory=list)

    @property
    def badge_letter(self) -> str:
        return RELEVANCE_DESCRIPTIONS[self.relevance][0]

    @property
    def description(self) -> str:
        return RELEVANCE_DESCRIPTIONS[self.relevance][1]

    @property
    def strong_sample(self) -> bool:
        return self.relevance == Relevance.strong_sample


class Relevance(Enum):
    essential = "Essential"
    probably_useful = "Probably useful"
    to_inspect = "To inspect"
    probably_useless = "Probably useless"
    useless = "Useless"
    strong_sample = "Strong sample testcase"

RELEVANCE_DESCRIPTIONS = {
    Relevance.essential: (
        "E",
        "Removing this testcase would change the score of at least one unit test.",
    ),
    Relevance.probably_useful: (
        "P+",
        "This testcase is useful, but not essential from what I can tell (that's great!)",
    ),
    Relevance.to_inspect: (
        "I",
        "This testcase gives a very similar score as some other testcases for every "
        + "unit test; you might want to have a closer look whether you need it.",
    ),
    Relevance.probably_useless: (
        "P?",
        "This testcases is probably useless as there are other testcases which are at least as "
        + "strong across all unit tests (i.e. which always produce scores which are lower or at least "
        + "close to the score of this testcase)",
    ),
    Relevance.useless: (
        "U",
        "This testcase is useless, i.e. removing it does not even come close to "
        + "affecting scoring (for example because every unit test succeeds on them)",
    ),
    Relevance.strong_sample: (
        "!",
        "This sample testcase is relevant for scoring—that's... kind of disturbing to be honest.",
    ),
}


@dataclass
class TestcaseRelevance:
    relevance: Relevance
    sample: bool
    essential_for: list[str] = field(default_factory=list)
    strictly_dominated_by: list[str] = field(default_factory=list)
    similar_to: list[str] = field(default_factory=list)

    @property
    def badge_letter(self) -> str:
        return RELEVANCE_DESCRIPTIONS[self.relevance][0]

    @property
    def description(self) -> str:
        return RELEVANCE_DESCRIPTIONS[self.relevance][1]

    @property
    def strong_sample(self) -> bool:
        return self.relevance == Relevance.strong_sample


class LimitVerdict(Enum):
    OK = 1
    EXCEEDED = -1
    AMBIGUOUS = 0


class ScoreVerdict(Enum):
    OK = 0
    TOO_LOW = -1
    TOO_HIGH = 1


class UnitTest:
    """Functions for basic unit tests"""
    def __init__(self, task: str):
        self.task = task
        self.results = []
        self.stats = None

    @staticmethod
    def _check_limit(value: float, weak_limit: float, strong_limit: float):
        if value > weak_limit:
            return LimitVerdict.EXCEEDED
        if value < strong_limit:
            return LimitVerdict.OK
        return LimitVerdict.AMBIGUOUS

    @staticmethod
    def get_result(limits: LimitInfo, details: Evaluation):
        """Collect information about the evaluation.

        limits (dict): a dictionary with entries weak_time_limit and
                       strong_time_limit
        evaluation: the Evaluation object to study

        return ([unicode]): a list of reasons of failure:
                            time, time?, memory, memory? and possibly a
                            score < 1 (if the weak time and memory limits have
                            been satisfied)

        """
        result: list[str] = []

        # check time constraints
        timeverdict = UnitTest._check_limit(
            details["time"],
            limits["weak_time_limit"],
            limits["strong_time_limit"]
        )

        if (
            "wall clock limit exceeded" in (details["text"]) or
            details["time_limit_was_exceeded"]
        ):
            timeverdict = LimitVerdict.EXCEEDED
        if timeverdict == LimitVerdict.EXCEEDED:
            result.append("time")
        elif timeverdict == LimitVerdict.AMBIGUOUS:
            result.append("time?")

        # check memory constraints
        memverdict = UnitTest._check_limit(
            details["memory"] / 2**20,
            limits["weak_mem_limit"],
            limits["strong_mem_limit"],
        )

        if (
            ("violating memory limits" in (details["text"])) or
            ("Execution killed by signal" in (details["text"]))
        ):
            memverdict = LimitVerdict.EXCEEDED

        if memverdict == LimitVerdict.EXCEEDED:
            result.append("memory")
        elif memverdict == LimitVerdict.AMBIGUOUS:
            result.append("memory?")

        # check solution (if possible)
        if UnitTest.meaningful_score(result) and details["score"] is not None:
            result.append(details["score"])

        return result

    @staticmethod
    def ignore(reason: str):
        return UnitTest.is_score(reason) or reason in ("time?", "memory?")

    @staticmethod
    def is_score(reason: str):
        try:
            float(reason)
            return True
        except Exception:
            return False

    @staticmethod
    def remove_scores(results: list[str]):
        return [reason for reason in results if not UnitTest.is_score(reason)]

    @staticmethod
    def compare_score(score: float, interval: tuple[float, float]):
        if score < interval[0]:
            return ScoreVerdict.TOO_LOW
        if score > interval[1]:
            return ScoreVerdict.TOO_HIGH
        return ScoreVerdict.OK

    @staticmethod
    def meaningful_score(results: list[str]):
        """Test whether the score actually makes sense
        """
        return not ("time" in results or "memory" in results)

    @staticmethod
    def is_interval(value: object):
        if not isinstance(value, list) and not isinstance(value, tuple):
            return False
        if len(value) != 2:
            return False

        return UnitTest.is_score(value[0]) and UnitTest.is_score(value[1])

    @staticmethod
    def get_intervals(expectations: list) -> list[tuple[float, float]]:
        return [(x[0], x[1]) for x in expectations if UnitTest.is_interval(x)]

    @staticmethod
    def remove_intervals(expectations: list):
        return [x for x in expectations if not UnitTest.is_interval(x)]

    @staticmethod
    def judge_score(score: float, intervals: list[tuple[float, float] | None]):
        comparisons = [UnitTest.compare_score(score, i) for i in intervals if i]

        if any(x == ScoreVerdict.TOO_LOW for x in comparisons):
            return ScoreVerdict.TOO_LOW
        if any(x == ScoreVerdict.TOO_HIGH for x in comparisons):
            return ScoreVerdict.TOO_HIGH
        return ScoreVerdict.OK

    THRESHOLD_LAX = .1
    THRESHOLD_STRICT = .05
    THRESHOLD_VERY_STRICT = .01

    GRP_IGNORED = "You specified that the outcome of this group should " \
                  "be ignored (please only do this if you're really " \
                  "sure that's what you want)."
    GRP_TOO_LOW = "The submission failed for a reason you did not " \
                  "expect (or score too low)."
    GRP_AMBIGUOUS = "It is not clear whether the submission respects " \
                    "the limits."
    GRP_TOO_HIGH =  "You expected the submission to fail, but it didn't " \
                    "(or score too high)."
    GRP_OKAY = "... all shall be well"
    FAILED = "FAILED"
    OKAY = "OKAY"
    AMBIG = "AMBIGUOUS"
    IGN = "IGNORED"
    IMPOSSIBLE_EXPECTATIONS = "N.B.: The expectations for this group " \
                              "cannot be satisfied (expected failure due " \
                              "to time or memory constraints, but at the " \
                              "same time expected a positive score)."
    NEGATIVE_SCORE_EXPECTED = "N.B.: You expected a negative score for " \
                              "this group---why?"

    @staticmethod
    def compute_group_verdict(
        expected: list[str | tuple[float, float]],
        testcase_results: list[list[str]],
        scores: list[float]
    ):
        """Determine the verdict and a reason for a single group of a unit test.

        expected: the expectations declared for this group
        testcase_results: the results obtained for each of the group's testcases.
        scores: the score for each testcase.

        """
        results = set(reason for r in testcase_results
                             for reason in UnitTest.remove_scores(r))
        meaningful_scores = [
            score
            for r, score in zip(testcase_results, scores)
            if UnitTest.meaningful_score(r)
        ]

        # check score
        score_expectations = UnitTest.get_intervals(expected) or [(1.0, 1.0)]
        score_verdict: ScoreVerdict
        if meaningful_scores:
            subtask_score = min(meaningful_scores)
            score_verdict = UnitTest.judge_score(subtask_score,
                                                 score_expectations)
        else:
            score_verdict = ScoreVerdict.OK

        missing: list[str] = []

        # judge this group
        if "arbitrary" in expected:
            res = (1337, UnitTest.IGN, UnitTest.GRP_IGNORED)

        # check time and memory
        elif any(x not in expected for x in results if not UnitTest.ignore(x)):
            res = (-1, UnitTest.FAILED, UnitTest.GRP_TOO_LOW)

        elif score_verdict == ScoreVerdict.TOO_LOW:
            res = (-1, UnitTest.FAILED, UnitTest.GRP_TOO_LOW)

        # no "time" or "memory" verdict, maybe "time?" or "memory?"?
        elif any(x.endswith("?") and x[:-1] not in expected for x in results):
            res = (0, UnitTest.AMBIG, UnitTest.GRP_AMBIGUOUS)

        # time and memory limits okay---but is this a bad thing?
        elif ("time" in expected or "memory" in expected) and (
            "time" not in results and "memory" not in results
        ):
            res = (-1, UnitTest.FAILED, UnitTest.GRP_TOO_HIGH)
            missing = (["time"] if "time" in expected else []) + (
                ["memory"] if "memory" in expected else []
            )

        elif score_verdict == ScoreVerdict.OK:
            res = (1, UnitTest.OKAY, UnitTest.GRP_OKAY)

        else:
            res = (-1, UnitTest.FAILED, UnitTest.GRP_TOO_HIGH)

        return res, missing

    @staticmethod
    def is_sample_subtask(subtask):
        return subtask["max_score"] == 0

    def check_unit_test(self, sol_name, sr, submission_info):
        """Check whether a unit test submission behaved as expected.
        """
        prec = submission_info["score_precision"]
        expectations = submission_info["expected"]

        sample_score = 0
        total_score = 0

        useful: set[str] = set()
        essential: set[str] = set()
        all_cases = {c["idx"] for s in sr for c in s["testcases"]}
        dominated = {d: {c for c in all_cases if c != d} for d in all_cases}

        for subtask in sr:
            idx = str(subtask["idx"])
            expected = expectations[idx]
            scores: list[float] = []
            results: list[list[str]] = []

            for tc in subtask["testcases"]:
                r = UnitTest.get_result(submission_info["limits"], tc)
                this_score = tc.get("score", 0.0)
                scores.append(this_score)
                results.append(r)

            subtask["verdict"], missing = UnitTest.compute_group_verdict(
                expected, results, scores
            )

            for tc, r in zip(subtask["testcases"], results):
                line = UnitTest.case_line(r, expected, missing)
                grader_text = format_status_text(tc["text"]).strip()

                tc["line"] = line
                tc["grader"] = grader_text
                # always give full feedback for a unit test
                tc["show_in_restricted_feedback"] = True
                tc["show_in_oi_restricted_feedback"] = True

            subtask["max_runtime"] = max(
                (c["time"] for c in subtask["testcases"]), default=None
            )
            subtask["max_memory"] = max(
                (c["memory"] for c in subtask["testcases"]), default=None
            )

            if UnitTest.is_sample_subtask(subtask):
                # in a sample subtask each testcase is effectively worth 1 point
                sample_score += round(sum(scores), prec)
            else:
                total_score += subtask["score"]

                """
                Check testcase utility
                """
                for i, tc in enumerate(subtask["testcases"]):
                    codename = tc["idx"]
                    if UnitTest.essential_testcase(scores, i):
                        essential.add(codename)
                    elif not UnitTest.weak_testcase(scores, i):
                        useful.add(codename)
                    dominated[codename] &= {
                        subtask["testcases"][j]["idx"]
                        for j in UnitTest.dominated_by(scores, i)
                    }

        score_okay = (UnitTest.judge_score(total_score,
                                           [submission_info["expected_score"]])
                          == ScoreVerdict.OK)
        okay = score_okay and not any(s["verdict"][0] <= 0 for s in sr)
        sample_score_okay = None
        has_sample_subtask = any(s for s in sr if UnitTest.is_sample_subtask(s))
        if has_sample_subtask:
            sample_score = round(sample_score, prec)
            sample_score_okay = (UnitTest.judge_score(sample_score,
                                    [submission_info["expected_sample_score"]])
                                    == ScoreVerdict.OK)
            okay &= sample_score_okay

        R = {
            "subtasks": sr,
            "verdict": (1, UnitTest.OKAY) if okay else (0, UnitTest.FAILED),
            "score_okay": score_okay,
            "sample_score_okay": sample_score_okay,
            "score": total_score,
            "sample_score": sample_score,
            "expected_score": submission_info["expected_score_info"],
            "expected_sample_score": submission_info["expected_sample_score_info"],
            "dominated": {d: list(u) for d, u in dominated.items()},
            "essential": list(essential),
            "useful": list(useful),
        }

        self.results.append(
            {
                "name": sol_name,
                "criteria": submission_info,
                "score": total_score,
                "details": sr,
                "result": R,
                "useful": useful,
                "essential": essential,
                "dominated": dominated
            }
        )

    @staticmethod
    def case_line(
        results: list[str],
        expected: list[str | tuple[float, float]],
        missing: list[str],
    ):
        """Information about a single testcase as part of a group
           This function returns a list of pairs, where the first entry
           visualises the respective result and the second one is >0
           iff the result is as expected
        """
        symbols = ["✓", "≈", "✗", "―"]

        def badness(reason, r):
            if reason in r:
                return 2
            elif reason + "?" in r:
                return 1
            else:
                return 0

        def get_int(actual: int, expected: int):
            if actual > expected:
                return -1
            elif actual == expected:
                return 1
            else:
                return 0

        line: list[tuple[str, int]] = []

        # TODO: do something more clever here, like marking the time entry red when we
        # expected TLE for this group but all cases ran in time and memory?
        for reason in ["time", "memory"]:
            this_badness = badness(reason, results)
            exp_badness = badness(reason, expected)

            if reason in missing:
                line.append((symbols[this_badness], -1))
            else:
                line.append((symbols[this_badness], get_int(this_badness, exp_badness)))

        if UnitTest.meaningful_score(results):
            scores = [x for x in results if UnitTest.is_score(x)]
            assert len(scores) == 1
            line.append(
                (scores[0], 0)
            )  # TODO: let the score type do something clever here?
        else:
            line.append((symbols[-1], 0))

        if "arbitrary" in expected:
            for i in range(len(line)):
                line[i] = (line[i][0], 0)

        return line

    @staticmethod
    def essential_testcase(scores: list[float], idx: int):
        """
        Helper method for testcase utility that decides whether removing a
        given testcase from a given group would affect the scoring of a
        given submission

        scores (list): the scores of all testcases in this group on a
            given submission
        idx (int): the index of the testcase in question in the scores
            parameter
        parameter (list): the parameters of the current subtask
        """
        if len(scores) == 1:
            return True

        case_score = scores[idx]
        st_score = min(scores[:idx] + scores[(idx + 1):])

        return case_score + UnitTest.THRESHOLD_STRICT < st_score

    @staticmethod
    def weak_testcase(scores: list[float], idx: int):
        """
        Helper method for testcase utility that decides whether a testcase
        is a "weak" for a given group and submission, meaning whether it
        is useless if our goal is to enforce that the given unit test
        satisfies the expectations for the current group.

        scores (list): the scores of all testcases in this group on a
            given submission
        idx (int): the index of the testcase in question in the scores
            parameter
        """
        if UnitTest.essential_testcase(scores, idx):
            return False

        case_score = scores[idx]
        st_score = min(scores)

        return (
            case_score > 1.0 - UnitTest.THRESHOLD_VERY_STRICT or 
            case_score > st_score + UnitTest.THRESHOLD_LAX
        )

    @staticmethod
    def dominated_by(scores: list[float], idx: int):
        """
        Helper method for testcase utility that determines for a given testcase
        x all cases y in the current group such that x is (not necessarily
        strictly) weaker than y
        """
        return [i for i, s in enumerate(scores)
                  if s < scores[idx] + UnitTest.THRESHOLD_VERY_STRICT]

    @staticmethod
    def solid_header(text, status, depth):
        symbol = {2 : "▰", 3 : "═"}.get(depth, " ")

        base_space = remaining_line_length() - 15
        space = base_space - len(text) - len(status)
        return header(text + " " + (space - 2) * symbol + " " + status, depth)

    @staticmethod
    def color_code(status, desc, z=False):
        return {  -1 : red,
                       0 : str if z else yellow,
                       1 : green,
                    1337 : gray}[status](desc)

    @staticmethod
    def _present_verdict_ascii(sol_name, verdict, criteria):
        v = UnitTest.color_code

        def w(details, stat_desc, length, z=False):
            status, desc = stat_desc
            return pad_left(v(status, details.strip() + " " + desc, z), length)

        def myheader(name, status):
            status, desc, _ = status
            return UnitTest.solid_header(name, v(status, desc), depth=3)

        overall_verdict = verdict["verdict"][1]
        if verdict["verdict"][0]:
            overall_verdict = green(overall_verdict)
        else:
            overall_verdict = red(overall_verdict)

        with UnitTest.solid_header(f"Unit Test results for {sol_name}",
                                     overall_verdict, depth=2):
            for st in verdict["subtasks"]:
                with myheader(st["name"], st["verdict"]):
                    print_msg(st["verdict"][2], use_ellipsis=False)
                    print()
                    print(indent(side_by_side(
                        [bold("Code"), bold("Time"), bold("Memory"),
                        bold("Answer"), bold("Grader response")],
                        [0, 10, 20, 32, 42])))

                    for c in st["testcases"]:
                        l = [(b, (a)) for a, b in c["line"]]
                        ftime = "%.3fs" % c["time"]
                        if c["memory"] is None:
                            fmem = "??? MB"
                        else:
                            fmem = "%.1fMB" % (float(c["memory"]) / 2**20)
                        ftime = w(ftime, l[0], 8, z=True)
                        fmem = w(fmem, l[1], 10, z=True)
                        fans = v(*l[2], z=True)
                        fresp = add_line_breaks(c["grader"],
                                                remaining_line_length() - 44)

                        print(indent(side_by_side(
                            [c["idx"], ftime, fmem, fans, fresp],
                            [0, 8, 18, 32, 42])))

                    print()
                    print(indent("     max. runtime in this group: " +
                                    bold("{:.3f}s".format(st["max_runtime"]))))
                    print(indent("max. memory usage in this group: " +
                                    bold("%.1fMB" %
                                        (float(st["max_memory"]) / 2**20))))
            print()

        score_precision = criteria["score_precision"]
        score = verdict["score"]
        rounded_score = round(score, score_precision)
        if score != rounded_score:
            score = "{} ({})".format(rounded_score, score)

        score = green(score) if verdict["score_okay"] else red(score)
        expected_score = verdict["expected_score"]
        print_msg(f"score: {score}; expected: {expected_score}\n")

    def present_verdict_ascii(self):
        r = self.results[-1]
        UnitTest._present_verdict_ascii(r["name"], r["result"], r["criteria"])

    def print_summary_ascii(self):
        failed_tests = [R["name"] for R in self.results 
                                  if R["result"]["verdict"][0] == 0]

        box(f" Unit Test Statistics for Task \"{self.task}\" ",
            (
                red(f"{len(failed_tests)} unit test" +
                    f"{'s' if len(failed_tests) > 1 else ''} failed:") +
                "\n" + "\n".join(red(f) for f in failed_tests)
                if len(failed_tests) else
                green("All unit tests passed.")
            ))

    def tests_failed(self):
        return any(R["result"]["verdict"][0] == 0 for R in self.results)

    def _evaluate_testcase_relevance(self):
        if len(self.results) == 0:
            return

        subtasks = self.results[0]["result"]["subtasks"]
        targets = [[c["idx"] for c in st["testcases"]] 
                   for st in self.results[0]["details"]]
        cases = sorted({c for st in targets for c in st})
        essential_for: dict[str, list[str]] = {}
        useful: set[str] = set()
        dominated = {d: {c for c in cases if c != d} for d in cases}

        for u in self.results:
            useful |= set(u["useful"])

            for e in u["essential"]:
                if e not in essential_for:
                    essential_for[e] = []
                essential_for[e].append(u["name"])

            for tc in dominated:
                if tc in u["dominated"]:
                    dominated[tc] &= set(u["dominated"][tc])

        sample_cases: set[str] = set()
        for st_idx, parameter in enumerate(subtasks):
            if UnitTest.is_sample_subtask(parameter):
                sample_cases |= set(targets[st_idx])

        potentially_useful_cases = sorted(c for c in useful if c not in essential_for)
        probably_useless: set[str] = set()
        probably_useful: set[str] = set()
        to_inspect: set[str] = set()
        strictly_dominated: dict[str, list[str]] = {}
        similar_to: dict[str, list[str]] = {}

        for tc in potentially_useful_cases:
            strict_dominators = [d for d in dominated[tc] if tc not in dominated[d]]
            if strict_dominators:
                probably_useless.add(tc)
                strictly_dominated[tc] = sorted(strict_dominators[:])
            elif len(dominated[tc]) == 0:
                probably_useful.add(tc)
            else:
                to_inspect.add(tc)
                component = {d for d in dominated[tc] if tc in dominated[d]}
                similar_to[tc] = sorted(component)

        self.stats: dict[str, TestcaseRelevance] = {}
        for tc in cases:
            if tc in sample_cases and (tc in essential_for or tc in probably_useful):
                relevance = Relevance.strong_sample
            elif tc in essential_for:
                relevance = Relevance.essential
            elif tc in probably_useful:
                relevance = Relevance.probably_useful
            elif tc in to_inspect:
                relevance = Relevance.to_inspect
            elif tc in probably_useless:
                relevance = Relevance.probably_useless
            else:
                relevance = Relevance.useless
            self.stats[tc] = TestcaseRelevance(
                relevance,
                sample=tc in sample_cases,
                essential_for=essential_for.get(tc, []),
                strictly_dominated_by=strictly_dominated.get(tc, []),
                similar_to=similar_to.get(tc, []),
            )

    def print_testcase_importance_ascii(self):
        if self.stats is None:
            self._evaluate_testcase_relevance()
        assert self.stats is not None, \
            "No unit tests specified, can't determine testcase importance"
        
        def get_cases(r):
            return {tc: s for tc, s in self.stats.items() if s.relevance == r}

        def has_cases(r):
            return len(get_cases(r)) > 0

        def color(c):
            stats = self.stats[c]
            if stats.sample:
                if stats.strong_sample:
                    return yellow(c)
                else:
                    return gray(c)
            elif stats.relevance == Relevance.essential:
                return purple(c)
            elif stats.relevance == Relevance.probably_useful:
                return lightgreen(c)
            elif stats.relevance == Relevance.to_inspect:
                return blue(c)
            elif stats.relevance == Relevance.probably_useless:
                return orange(c)
            else:
                return red(c)

        def nice(c):
            return str(c)

        def nice_list(L):
            return ", ".join(nice(c) for c in sorted(L))

        targets = [[c["idx"] for c in st["testcases"]] 
                   for st in self.results[0]["details"]]
        cases = sorted({c for st in targets for c in st})

        with header("Testcase utility", 2):
            with header("Overview", 3):
                print_msg(" ".join(color(c) for c in cases),
                          use_ellipsis=False)
                print()

            if has_cases(Relevance.essential):
                with header(purple("Essential"), 3):
                    print_msg("The following testcases are essential, i.e. "
                              "removing any of them would immediately affect "
                              "scoring substantially (while this means they "
                              "are strong cases, you should maybe worry about "
                              "the quality of your other testcases):",
                              use_ellipsis=False)
                    print()
                    for c, stats in get_cases(Relevance.essential).items():
                        print_msg(
                            purple(
                                bold(nice(c)) + " is essential for "
                                "the following submission(s): "
                                + ", ".join(stats.essential_for)
                            ),
                            use_ellipsis=True,
                        )
                    print()

            if has_cases(Relevance.probably_useful):
                with header(lightgreen("Probably useful"), 3):
                    print_msg("The following testcases are useful, but not "
                              "essential from what I can tell (that's great!):",
                              use_ellipsis=False)
                    print()
                    print_msg(
                        lightgreen(
                            nice_list(get_cases(Relevance.probably_useful).keys())
                        ),
                        use_ellipsis=False,
                    )
                    print()

            if has_cases(Relevance.to_inspect):
                with header(blue("To inspect"), 3):
                    print_msg("For each fixed submission, the following "
                              "testcases get very similar scores; you might "
                              "want to have a closer look whether you need all "
                              "of them:", use_ellipsis=False)
                    print()

                    # We assume for simplicity that the graph of mutual
                    # domination is transitive; this might not be entirely true
                    # (due to the thresholds we set), but we're not going to
                    # solve the clique problem here (and we're in the case that
                    # the task author should have a closer look anyhow...)
                    X = set()
                    for c, stats in get_cases(Relevance.to_inspect).items():
                        component = frozenset(stats.similar_to) | {c}
                        if component not in X:
                            X.add(component)
                            print_msg(blue("[" + nice_list(component) + "]"),
                                      use_ellipsis=True)

                    print()

            if has_cases(Relevance.probably_useless):
                with header(orange("Probably useless"), 3):
                    print_msg("The following testcases are probably useless as "
                              "there are other testcases which are at least as "
                              "strong across all submissions (i.e. which always "
                              "produce scores which are lower or at least "
                              "close to the score of this testcase)",
                              use_ellipsis=False)
                    print()
                    for c, stats in get_cases(Relevance.probably_useless).items():
                        print_msg(
                            orange(
                                bold(nice(c))
                                + " is dominated by each of the following: "
                                + nice_list(stats.strictly_dominated_by)
                            ),
                            use_ellipsis=True,
                        )
                    print()

            if has_cases(Relevance.useless):
                with header(red("Useless"), 3):
                    print_msg("The following testcases are useless, i.e. "
                              "removing them does not even come close to "
                              "affecting scoring (for example because every "
                              "submission succeeds on them):",
                              use_ellipsis=False)
                    print()
                    print_msg(
                        red(nice_list(get_cases(Relevance.useless).keys())),
                        use_ellipsis=False,
                    )
                    print()

            if has_cases(Relevance.strong_sample):
                with header(yellow("Warning: strong public testcases"), 3):
                    print_msg("At least one public testcase is relevant for "
                              "scoring (listed below, see the above output for "
                              "further details)—that's... kind of disturbing "
                              "to be honest.", use_ellipsis=False)
                    print()
                    print_msg(
                        yellow(nice_list(get_cases(Relevance.strong_sample).keys())),
                        use_ellipsis=False,
                    )
                    print()

class GerSolutionChecker:
    def __init__(
        self,
        base_url: str,
        username: str,
        admin_token: str
    ):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.admin_token = admin_token
        self.session = requests.Session()
        self.auth_header: dict[str, str] = {}

    @staticmethod
    def _extract_error_message(err: requests.exceptions.HTTPError) -> str:
        if err.response is not None:
            try:
                json_data = err.response.json()
                if "error" in json_data:
                    return json_data["error"]
            except Exception:
                pass
            if err.response.text:
                return err.response.text.strip()
        return str(err)

    def login(self):
        login_url = f"{self.base_url}/api/login"
        data = {"admin_token": self.admin_token, "username": self.username}
        try:
            response = self.session.post(login_url, data=data)
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            err_msg = self._extract_error_message(e)
            raise RuntimeError(
                f"Login with admin token failed: {err_msg}"
            ) from None

        res_data = response.json()
        self.auth_header = {"X-CMS-Authorization": res_data["login_data"]}
        logger.info("Successfully logged in with admin token as %s.", self.username)

    def submit(self, task_name: str, file_paths: str) -> str:
        task_list_url = f"{self.base_url}/api/task_list"
        response = self.session.get(task_list_url, headers=self.auth_header)
        response.raise_for_status()
        tasks = response.json().get("tasks", [])
        submission_format = []
        for t in tasks:
            if t["name"] == task_name:
                submission_format = t.get("submission_format", [])
                break
        assert submission_format, f"Task {task_name} not found in task list"

        submit_url = f"{self.base_url}/api/{task_name}/submit"
        filenames = [os.path.basename(fp) for fp in file_paths]
        files = {}
        for fmt in submission_format:
            files[fmt] = (filenames[0], open(file_paths[0], "rb")) # FIXME!

        response = self.session.post(
            submit_url,
            files=files,
            headers=self.auth_header,
        )
        response.raise_for_status()
        return response.json().get("id")

    def poll_status(
        self, task_name: str, filename: str, submission_id: str
    ) -> dict[str, Any]:
        status_url = f"{self.base_url}/tasks/{task_name}/submissions/{submission_id}"
        while True:
            response = self.session.get(status_url, headers=self.auth_header)
            response.raise_for_status()
            data = response.json()
            # status 5 is SCORED, 2 is COMPILATION_FAILED
            if data.get("status") in [2, 5]:
                return data
            time.sleep(2)

    def get_submission_details(
        self, task_name: str, submission_id: str
    ) -> list[dict[str, Any]] | None:
        endpoint = "full_details"
        url = (
            f"{self.base_url}/api/{task_name}/submissions/"
            f"{submission_id}/{endpoint}"
        )
        response = self.session.get(url, headers=self.auth_header)
        response.raise_for_status()
        return response.json().get("details")

def main():
    parser = argparse.ArgumentParser(description="CMS Solution Checker")
    parser.add_argument(
        "--checks-json",
        "-c",
        required=True,
        help="Path to solution_checks.json",
    )
    parser.add_argument(
        "--url",
        "-u",
        required=True,
        help="CMS contest URL (e.g. http://localhost:8888/contest)",
    )
    parser.add_argument("--task", "-t", required=True, help="Task name")
    parser.add_argument("--username", "-U", required=True, help="CMS username")
    parser.add_argument(
        "--admin-token", "-a", help="CMS contest admin token",
        required=True
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true", help="Disable non-warnings"
    )

    args = parser.parse_args()

    logger.setLevel(logging.WARNING if args.quiet else logging.INFO)
    ch = logging.StreamHandler()
    ch.setFormatter(RedAlertFormatter())
    logger.addHandler(ch)

    if not os.path.exists(args.checks_json):
        logger.error("%s not found.", args.checks_json)
        return 1

    with open(args.checks_json, "r") as f:
        checks = json.load(f)

    try:
        checker = GerSolutionChecker(
            args.url,
            args.username,
            admin_token=args.admin_token,
        )
        checker.login()

        submissions = {}
        logger.info("Submitting %d solutions...", len(checks))
        for criteria in checks:
            sol_path = criteria.get("filenames")
            sub_id = checker.submit(args.task, sol_path)
            submissions[sol_path[0]] = (sub_id, criteria)
            logger.info("Submitted %s: %s", sol_path[0].split("/")[-1], sub_id)

        logger.info("Waiting for evaluations...")

        u = UnitTest(args.task)

        for sol_path, (sub_id, criteria) in submissions.items():
            sol_name = sol_path.split("/")[-1]
            status = checker.poll_status(args.task, sol_name, sub_id)
            
            if status is None:
                logger.error(f"Evaluation of unit test {sol_name} failed.")
                return 1
            if status.get("status") == 2:
                logger.error(f"Compilation of unit test {sol_name} failed.")
                return 1

            details = checker.get_submission_details(args.task, sub_id)
            u.check_unit_test(sol_name, details, criteria["additional_info"])          
            u.present_verdict_ascii()
            print()

        u.print_summary_ascii()
        print()
        u.print_testcase_importance_ascii()

        return 1 if u.tests_failed() else 0

    except (ValueError, RuntimeError) as e:
        logger.error("%s", e)
        return 1
    except requests.exceptions.HTTPError as e:
        err_msg = GerSolutionChecker._extract_error_message(e)
        status_code = e.response.status_code if e.response is not None else "unknown"
        logger.error("API error (%s): %s", status_code, err_msg)
        return 1


if __name__ == "__main__":
    sys.exit(main())
