#!/usr/bin/env python3
"""Pins how the site is deployed: the shape of .github/workflows/deploy.yml and the behaviour of scripts/ci/changed-since-last-run.sh.

The repo has no test framework, so this is a plain unittest file that uses only the standard library, like scripts/validate-site.py.
The `validate` job runs it on every pull request and before every deploy; run it from the repository root:

    python3 scripts/test-ci.py

Two kinds of check live here.
  * Workflow shape: the schedule and the missing push trigger, the draft rule, the `changed` job and the condition every other job carries, the Pages deploy job
    (rights, environment, steps) and the main-only gate. Each job's `if:` is evaluated for an event with GitHub's expression rules, so the checks judge what a run
    would do and not which words a line holds. The readers handle only the shapes this workflow uses and fail on any other, so a new shape is noticed.
  * The script, run for real in a scratch folder with a fake `gh` first on PATH and a temporary GITHUB_OUTPUT.
"""
import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_FILE = 'deploy.yml'
WORKFLOW_PATH = ROOT / '.github' / 'workflows' / WORKFLOW_FILE
SCRIPT = ROOT / 'scripts' / 'ci' / 'changed-since-last-run.sh'

RAW = WORKFLOW_PATH.read_text(encoding='utf-8')
CODE = '\n'.join(line for line in RAW.split('\n') if not line.strip().startswith('#'))

# The header comment is hard-wrapped; the sentences it pins are compared with the comment markers and line breaks folded into single spaces
HEADER = re.sub(r'\s*\n#\s*', ' ', RAW)

RULE = "github.event_name != 'pull_request' || github.event.pull_request.draft == false"
BUILD = "needs.changed.outputs.build == 'true'"
MAIN_ONLY = "github.ref == 'refs/heads/main' && github.event_name != 'pull_request'"


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------------
# Readers for the workflow. They read only what this file uses and raise on anything else.

def evaluate(source, context):
    """Evaluates the subset of GitHub's expression language the workflow uses: dotted context names, string, bool and null literals, ==, !=, !, &&, || and brackets."""
    text = re.sub(r'^\s*\$\{\{\s*|\s*\}\}\s*$', '', source)
    tokens = [m.group(1) for m in re.finditer(r"\s*('(?:[^']|'')*'|==|!=|&&|\|\||!|\(|\)|[A-Za-z_][\w.]*|\d+)", text)]
    if len(''.join(tokens)) != len(re.sub(r'\s+', '', text)):
        raise AssertionError(f'unsupported characters in: {source}')
    pos = [0]

    def peek():
        return tokens[pos[0]] if pos[0] < len(tokens) else None

    def take():
        if pos[0] >= len(tokens):
            raise AssertionError(f'the expression ends too early: {source}')
        token = tokens[pos[0]]
        pos[0] += 1
        return token

    def truthy(value):
        return not (value is None or value is False or value == 0 or value == '')

    def to_number(value):
        # a mixed-type comparison turns both sides into numbers: null is 0, a bool is 0 or 1, an empty string is 0, any other non-numeric string is NaN
        if value is None:
            return 0.0
        if isinstance(value, str):
            if value.strip() == '':
                return 0.0
            try:
                return float(value)
            except ValueError:
                return float('nan')
        return float(value)

    def loosely_equal(a, b):
        if isinstance(a, str) and isinstance(b, str):
            return a.lower() == b.lower()
        if a is None and b is None:
            return True
        if type(a) is type(b):
            return a == b
        return to_number(a) == to_number(b)

    def primary():
        token = take()
        if token == '(':
            value = parse_or()
            if take() != ')':
                raise AssertionError(f'missing ) in: {source}')
            return value
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        if token == 'true':
            return True
        if token == 'false':
            return False
        if token == 'null':
            return None
        if token.isdigit():
            return int(token)
        if token not in context:
            raise AssertionError(f'{token} is a function or a context value this check does not model (in: {source})')
        return context[token]

    def unary():
        if peek() == '!':
            take()
            return not truthy(unary())
        return primary()

    def equality():
        left = unary()
        if peek() in ('==', '!='):
            op = take()
            equal = loosely_equal(left, unary())
            return equal if op == '==' else not equal
        return left

    def parse_and():
        value = equality()
        while peek() == '&&':
            take()
            right = equality()
            value = right if truthy(value) else value
        return value

    def parse_or():
        value = parse_and()
        while peek() == '||':
            take()
            right = parse_and()
            value = value if truthy(value) else right
        return value

    result = parse_or()
    if pos[0] != len(tokens):
        raise AssertionError(f'trailing tokens in: {source}')
    return truthy(result)


def jobs_of(code):
    """The jobs of a workflow as (name, job-level if, needs). Step-level lines sit deeper than four spaces and are not read."""
    start = re.search(r'^jobs:\s*$', code, re.M)
    if not start:
        raise AssertionError('the workflow has no jobs: block')
    jobs = []
    for line in code[start.end():].split('\n')[1:]:
        if re.match(r'\S', line):
            break
        header = re.match(r'^ {2}([\w-]+):\s*$', line)
        if line.strip() != '' and re.match(r'^ {1,2}\S', line) and not header:
            raise AssertionError(f'a line under jobs: that is not a plain job header (a flow-style job, a quoted name or a comment after the name?): {line!r}')
        if header:
            jobs.append({'name': header.group(1), 'condition': None, 'needs': []})
            continue
        if not jobs:
            continue
        current = jobs[-1]
        condition = re.match(r'^ {4}if:\s*(.+?)\s*$', line)
        if condition:
            if current['condition'] is not None:
                raise AssertionError(f"job {current['name']} has two job-level if: keys")
            current['condition'] = condition.group(1)
        if re.match(r'^ {4}needs:\s*$', line):
            raise AssertionError('block-style needs: is not read by this check, write it as needs: [a, b] or needs: a')
        needs = re.match(r'^ {4}needs:\s*(.+?)\s*$', line)
        if needs:
            current['needs'] = [n.strip() for n in needs.group(1).strip('[]').split(',')]
    if not jobs:
        raise AssertionError('the jobs: block holds no job')
    return jobs


def jobs_that_run(code, context):
    """Which jobs start for an event: the job's own if: must pass and every job it needs must have started."""
    jobs = jobs_of(code)
    ran = set()
    changed = True
    while changed:
        changed = False
        for job in jobs:
            if job['name'] in ran:
                continue
            passes = job['condition'] is None or evaluate(job['condition'], context)
            if passes and all(n in ran for n in job['needs']):
                ran.add(job['name'])
                changed = True
    return [j['name'] for j in jobs if j['name'] in ran]


def job_block(code, name):
    """The lines of one job, everything indented deeper than its `  name:` line."""
    lines = code.split('\n')
    at = next((i for i, l in enumerate(lines) if re.match(rf'^ {{2}}{name}:\s*$', l)), None)
    if at is None:
        raise AssertionError(f'the workflow has no job named {name}')
    block = []
    for line in lines[at + 1:]:
        if line.strip() != '' and not re.match(r'^ {3}', line):
            break
        block.append(line)
    return block


def trigger_names(code):
    lines = code.split('\n')
    at = next((i for i, l in enumerate(lines) if re.match(r'^on:\s*$', l)), None)
    if at is None:
        raise AssertionError('the workflow has no on: block')
    children = lines[at + 1:]
    first = next((l for l in children if l.strip() != ''), '')
    indent = len(first) - len(first.lstrip())
    if first.strip().startswith('-'):
        raise AssertionError('a block list under on: is not read by this check, write the triggers as a mapping')
    names = []
    for line in children:
        if re.match(r'\S', line):
            break
        m = re.match(rf'^ {{{indent}}}(\w+):', line)
        if m:
            names.append(m.group(1))
    return names


def trigger_block(code, trigger):
    lines = code.split('\n')
    at = next((i for i, l in enumerate(lines) if re.match(rf'^ {{2}}{trigger}:', l)), None)
    if at is None:
        raise AssertionError(f'the workflow has no {trigger} trigger')
    block = []
    for line in lines[at + 1:]:
        if not re.match(r'^ {4}', line):
            break
        block.append(line)
    return block


def indented_after(lines, header, indent):
    """The trimmed lines directly under `header` that are indented by exactly `indent` spaces."""
    at = lines.index(header) if header in lines else None
    if at is None:
        raise AssertionError(f'{header!r} is missing')
    found = []
    for line in lines[at + 1:]:
        if not re.match(rf'^ {{{indent}}}\S', line):
            break
        found.append(line.strip())
    return found


EVENTS = {
    'draft_pull_request': {'github.event_name': 'pull_request', 'github.event.pull_request.draft': True, 'github.ref': 'refs/pull/7/merge'},
    'ready_pull_request': {'github.event_name': 'pull_request', 'github.event.pull_request.draft': False, 'github.ref': 'refs/pull/7/merge'},
    'schedule_on_main': {'github.event_name': 'schedule', 'github.event.pull_request.draft': None, 'github.ref': 'refs/heads/main'},
    'dispatch_on_main': {'github.event_name': 'workflow_dispatch', 'github.event.pull_request.draft': None, 'github.ref': 'refs/heads/main'},
    'dispatch_on_branch': {'github.event_name': 'workflow_dispatch', 'github.event.pull_request.draft': None, 'github.ref': 'refs/heads/ci/x'},
}
# Look-alike refs that must never reach the deploy job. (GitHub compares strings without regard to case, so a branch called `Main` would pass the ref test; it is the
# environment's own branch policy and the write access needed to create the branch that stop it, which the spec cannot see.)
LOOK_ALIKE_REFS = ('refs/heads/main-x', 'refs/heads/release/main', 'refs/tags/main', 'refs/heads/main/x', 'refs/heads/ainmain', 'main', '')


def with_build(event, value):
    """An event as the job conditions see it once `changed` has written its output."""
    return {**EVENTS[event], 'needs.changed.outputs.build': value}


class EvaluatorTests(unittest.TestCase):
    """The readers above are what every workflow check rests on, so they get their own checks, with inputs the real workflow does not hold."""

    def test_given_two_strings_when_compared_then_case_is_ignored_and_a_mixed_pair_compares_as_numbers(self):
        ctx = {'a': 'Pull_Request', 'b': '', 'c': None, 'd': 'true'}
        self.assertTrue(evaluate("a == 'pull_request'", ctx))
        self.assertFalse(evaluate('a == false', ctx))      # a non-numeric string is NaN, not 0
        self.assertTrue(evaluate('b == false', ctx))       # an empty string is 0
        self.assertTrue(evaluate('c == false', ctx))       # null is 0
        self.assertFalse(evaluate('d == true', ctx))       # 'true' is NaN
        self.assertTrue(evaluate('c == null', ctx))

    def test_given_and_and_or_when_mixed_then_and_binds_first_and_the_operands_are_returned(self):
        ctx = {'t': True, 'f': False, 's': 'x', 'e': ''}
        self.assertTrue(evaluate('f || t && t', ctx))
        self.assertFalse(evaluate('f || f && t', ctx))
        self.assertTrue(evaluate('(f || t) && t', ctx))
        self.assertTrue(evaluate('s && t', ctx))
        self.assertFalse(evaluate('e || f', ctx))
        self.assertFalse(evaluate('!s', ctx))
        self.assertTrue(evaluate('!e', ctx))

    def test_given_a_function_a_chained_comparison_or_an_unknown_name_when_evaluated_then_the_reader_refuses_instead_of_guessing(self):
        for source in ('always()', "contains(a, 'x')", 'unknown == true', "a == 'x' == true", "a == 'x' ^", '(a == true'):
            with self.subTest(source):
                with self.assertRaises(AssertionError):
                    evaluate(source, {'a': 'x'})

    def test_given_a_workflow_with_jobs_when_read_then_job_level_if_and_needs_are_read_and_step_level_if_is_not(self):
        code = ('jobs:\n  a:\n    runs-on: x\n    steps:\n      - run: y\n        if: step_level\n'
                "  b:\n    needs: [a, c]\n    if: x == 'y'\n  c:\n    needs: a\n")
        jobs = jobs_of(code)
        self.assertEqual([(j['name'], j['condition'], j['needs']) for j in jobs], [('a', None, []), ('b', "x == 'y'", ['a', 'c']), ('c', None, ['a'])])

    def test_given_a_job_that_needs_a_skipped_job_when_the_jobs_are_read_then_it_is_skipped_too_even_when_declared_earlier(self):
        code = "jobs:\n  late:\n    needs: first\n  first:\n    if: x == 'go'\n  free:\n"
        self.assertEqual(jobs_that_run(code, {'x': 'go'}), ['late', 'first', 'free'])
        self.assertEqual(jobs_that_run(code, {'x': 'stop'}), ['free'])

    def test_given_shapes_the_readers_do_not_handle_when_read_then_they_raise(self):
        with self.assertRaises(AssertionError):
            jobs_of('jobs:\n  a:\n    needs:\n      - b\n')
        with self.assertRaises(AssertionError):
            jobs_of('jobs:\n  a:\n    if: x\n    if: y\n')
        with self.assertRaises(AssertionError):
            jobs_of('name: no jobs here\n')
        with self.assertRaises(AssertionError):
            trigger_names('on:\n  - push\n')

    def test_given_pull_request_target_or_a_second_workflow_when_listed_then_the_trigger_names_show_it(self):
        self.assertEqual(trigger_names('on:\n  pull_request_target:\n    types: [opened]\n  push:\n'), ['pull_request_target', 'push'])
        others = [p.name for p in (ROOT / '.github' / 'workflows').iterdir() if p.suffix in ('.yml', '.yaml')]
        self.assertEqual(others, [WORKFLOW_FILE], 'another workflow file exists: it needs the same draft rule and its own pins')


class TriggerTests(unittest.TestCase):
    def test_given_the_triggers_when_listed_then_main_is_deployed_by_the_schedule_at_00_00_utc_which_is_03_00_in_turkiye_and_no_push_trigger_is_left(self):
        self.assertEqual(trigger_names(CODE), ['schedule', 'pull_request', 'workflow_dispatch'])
        self.assertEqual(trigger_block(CODE, 'schedule'), ["    - cron: '0 0 * * *'"])

    def test_given_the_pull_request_and_dispatch_triggers_when_listed_then_the_draft_rule_types_are_named_and_dispatch_has_no_inputs(self):
        # `types:` replaces GitHub's default list (opened, synchronize, reopened), so all four are named; converted_to_draft stays out because its skipped run would
        # still join the concurrency group
        self.assertEqual(trigger_block(CODE, 'pull_request'), ['    branches: [ main ]', '    types: [opened, synchronize, reopened, ready_for_review]'])
        self.assertEqual(trigger_block(CODE, 'workflow_dispatch'), [])

    def test_given_the_whole_workflow_when_searched_then_no_condition_still_asks_for_a_push_event(self):
        # a scheduled run must deploy like a push did, so nothing may be limited to the push event
        self.assertIsNone(re.search(r"event_name\s*==\s*'push'", CODE, re.I))
        self.assertIsNone(re.search(r'github\.event\.(?:head_commit|before|after|commits)', CODE))

    def test_given_the_concurrency_block_when_read_then_main_runs_share_one_group_and_are_never_cancelled(self):
        # a scheduled run has github.ref = refs/heads/main; the `changed` job of one run must read the last success only after the run before it has finished
        self.assertIn("group: ddosoft-com-deploy-${{ github.ref == 'refs/heads/main' && 'main' || github.ref }}", CODE)
        self.assertRegex(CODE, r'(?m)^ {2}cancel-in-progress: false\s*$')

    def test_given_the_header_comment_when_read_then_it_tells_the_schedule_the_hotfix_command_the_pages_source_and_that_pull_requests_never_deploy(self):
        for sentence in (
            'once a day at 03:00 Türkiye time (00:00 UTC)',
            'Türkiye is UTC+3 all year, so the cron is `0 0 * * *`',
            'only when main has something new since the last successful run',
            'gh workflow run deploy.yml --ref main',
            'GitHub can start a scheduled run late',
            'Pull requests only validate and never deploy',
            'deploy from a branch',
            'which prints legacy',
            'as soon as a push lands, whatever this workflow does',
            'A dispatch from any other branch validates only',
            'pages-build-deployment',
            'stops scheduled runs after 60 days',
        ):
            self.assertIn(sentence, HEADER)
        self.assertIsNone(re.search(r'every push|each push|on a push to main', HEADER, re.I), 'the header still says main is deployed on every push')


class JobGatingTests(unittest.TestCase):
    def test_given_the_jobs_when_listed_then_changed_comes_first_has_no_needs_and_carries_the_draft_rule_itself(self):
        jobs = jobs_of(CODE)
        self.assertEqual([j['name'] for j in jobs], ['changed', 'validate', 'deploy'])
        self.assertEqual(jobs[0]['needs'], [])
        self.assertEqual(jobs[0]['condition'], RULE)

    def test_given_each_job_after_changed_when_read_then_it_needs_changed_and_its_condition_tests_the_build_output(self):
        for job in jobs_of(CODE)[1:]:
            with self.subTest(job['name']):
                self.assertIn('changed', job['needs'])
                self.assertIn(BUILD, job['condition'] or '')

    def test_given_the_validate_job_when_read_then_its_condition_is_the_draft_rule_in_brackets_and_the_build_output(self):
        self.assertEqual(jobs_of(CODE)[1]['condition'], f'({RULE}) && {BUILD}')
        self.assertEqual(jobs_of(CODE)[1]['needs'], ['changed'])

    def test_given_changed_says_build_when_each_event_arrives_then_the_jobs_that_start_are_the_ones_the_event_started_before(self):
        self.assertEqual(jobs_that_run(CODE, with_build('schedule_on_main', 'true')), ['changed', 'validate', 'deploy'])
        self.assertEqual(jobs_that_run(CODE, with_build('dispatch_on_main', 'true')), ['changed', 'validate', 'deploy'])
        # a dispatch on a branch validates but never deploys: the github-pages environment only accepts main
        self.assertEqual(jobs_that_run(CODE, with_build('dispatch_on_branch', 'true')), ['changed', 'validate'])
        self.assertEqual(jobs_that_run(CODE, with_build('ready_pull_request', 'true')), ['changed', 'validate'])

    def test_given_changed_says_do_not_build_when_a_scheduled_run_arrives_then_only_changed_runs(self):
        self.assertEqual(jobs_that_run(CODE, with_build('schedule_on_main', 'false')), ['changed'])

    def test_given_a_build_output_that_is_missing_or_anything_but_true_when_the_jobs_are_read_then_nothing_builds(self):
        for value in ('', 'false', 'TRUE ', 'yes', '1'):
            with self.subTest(value):
                self.assertEqual(jobs_that_run(CODE, {**EVENTS['schedule_on_main'], 'needs.changed.outputs.build': value}), ['changed'])

    def test_given_a_draft_pull_request_when_the_jobs_are_read_then_nothing_starts_not_even_changed(self):
        self.assertEqual(jobs_that_run(CODE, with_build('draft_pull_request', 'true')), [])


class DeployJobTests(unittest.TestCase):
    def deploy(self):
        return next(j for j in jobs_of(CODE) if j['name'] == 'deploy')

    def test_given_the_deploy_job_when_read_then_it_needs_changed_and_validate_and_its_condition_is_exactly_build_and_main_and_not_a_pull_request(self):
        self.assertEqual(self.deploy()['needs'], ['changed', 'validate'])
        self.assertEqual(self.deploy()['condition'], f'{BUILD} && {MAIN_ONLY}')

    def test_given_each_event_when_the_deploy_condition_is_evaluated_then_only_the_schedule_and_a_dispatch_on_main_can_pass_and_only_when_changed_says_build(self):
        condition = self.deploy()['condition']
        self.assertTrue(evaluate(condition, with_build('schedule_on_main', 'true')))
        self.assertTrue(evaluate(condition, with_build('dispatch_on_main', 'true')))
        self.assertFalse(evaluate(condition, with_build('schedule_on_main', 'false')))
        self.assertFalse(evaluate(condition, with_build('dispatch_on_branch', 'true')))
        self.assertFalse(evaluate(condition, with_build('ready_pull_request', 'true')))
        self.assertFalse(evaluate(condition, with_build('draft_pull_request', 'true')))
        for ref in LOOK_ALIKE_REFS:
            self.assertFalse(evaluate(condition, {**with_build('dispatch_on_main', 'true'), 'github.ref': ref}), ref)
            self.assertFalse(evaluate(condition, {**with_build('schedule_on_main', 'true'), 'github.ref': ref}), ref)

    def test_given_no_job_condition_when_read_then_none_uses_a_status_function_that_would_run_a_job_after_a_skipped_or_failed_one(self):
        for job in jobs_of(CODE):
            self.assertIsNone(re.search(r'\b(?:always|success|failure|cancelled)\s*\(', job['condition'] or ''), job['name'])

    def test_given_the_deploy_job_when_read_then_it_keeps_the_rights_and_the_environment_it_had_for_a_push(self):
        lines = job_block(CODE, 'deploy')
        self.assertEqual(indented_after(lines, '    permissions:', 6), ['contents: read', 'pages: write', 'id-token: write'])
        self.assertEqual(indented_after(lines, '    environment:', 6), ['name: github-pages', 'url: ${{ steps.deployment.outputs.page_url }}'])
        self.assertEqual([l for l in lines if re.match(r'^ {4}runs-on:', l)], ['    runs-on: ubuntu-latest'])

    def test_given_the_deploy_job_when_read_then_its_steps_are_the_pages_steps_in_order_and_nothing_else(self):
        steps = [l.strip() for l in job_block(CODE, 'deploy') if re.match(r'^ {6}- ', l) or re.match(r'^ {8}(uses|id):', l) or re.match(r'^ {10}path:', l)]
        self.assertEqual(steps, [
            '- name: Checkout', 'uses: actions/checkout@v4',
            '- name: Setup Pages', 'uses: actions/configure-pages@v4',
            '- name: Upload artifact', 'uses: actions/upload-pages-artifact@v3', "path: '.'",
            '- name: Deploy to GitHub Pages', 'id: deployment', 'uses: actions/deploy-pages@v4',
        ])

    def test_given_the_workflow_when_searched_then_nothing_writes_back_to_main_so_no_bot_commit_can_make_the_next_night_look_changed(self):
        # a release job that commits a version bump after its run would put that bump into the next night's diff and rebuild every night; this workflow has none
        for word in ('git push', 'git commit', 'git config', 'contents: write', 'DDOSOFT_PAT', 'secrets.'):
            self.assertNotIn(word, CODE, word)


class ChangedJobTests(unittest.TestCase):
    def block(self):
        return job_block(CODE, 'changed')

    def test_given_the_changed_job_when_read_then_it_holds_actions_read_and_contents_read_and_nothing_else(self):
        self.assertEqual(sorted(indented_after(self.block(), '    permissions:', 6)), ['actions: read', 'contents: read'])

    def test_given_the_changed_job_when_read_then_it_checks_out_only_the_script_folder_without_keeping_the_token(self):
        lines = self.block()
        at = next((i for i, l in enumerate(lines) if l.startswith('      - uses: actions/checkout@')), None)
        self.assertIsNotNone(at, 'the changed job has no checkout step')
        self.assertRegex(lines[at], r'^ {6}- uses: actions/checkout@[0-9a-f]{40} # v\d+(?:\.\d+){0,2}$')
        end = at + 1
        while end < len(lines) and not re.match(r'^ {6}- ', lines[end]):
            end += 1
        # everything under the step's with: is listed, so a `ref:` or a `path:` cannot change which script the job reads
        self.assertEqual([l for l in lines[at + 1:end] if l.strip() != ''], ['        with:', '          sparse-checkout: scripts/ci', '          persist-credentials: false'])

    def test_given_the_decide_step_when_read_then_it_is_exactly_the_script_call_with_its_environment_and_nothing_else(self):
        lines = self.block()
        ident = next((i for i, l in enumerate(lines) if re.match(r'^ {8}id: decide\s*$', l)), None)
        self.assertIsNotNone(ident, 'the changed job has no step with id: decide')
        start = ident
        while start > 0 and not re.match(r'^ {6}- ', lines[start]):
            start -= 1
        end = ident + 1
        while end < len(lines) and not re.match(r'^ {6}- ', lines[end]):
            end += 1
        # exact lines: a suffix on the run line (`|| true`), a changed file name or a changed value would each break the daily deploy without failing anything else
        self.assertEqual([l for l in lines[start:end] if l.strip() != ''], [
            '      - name: Decide whether main has something new',
            '        id: decide',
            '        env:',
            '          GH_TOKEN: ${{ github.token }}',
            '          GH_REPO: ${{ github.repository }}',
            '          WORKFLOW_FILE: deploy.yml',
            '          HEAD_SHA: ${{ github.sha }}',
            '          EVENT_NAME: ${{ github.event_name }}',
            '        run: bash scripts/ci/changed-since-last-run.sh',
        ])
        self.assertEqual([l for l in lines if re.match(r'^ {6}build:', l)], ['      build: ${{ steps.decide.outputs.build }}'])
        self.assertEqual([l for l in lines if re.match(r'^ {4}env:', l)], [], 'the changed job has a job-level env: block')
        self.assertEqual([l for l in lines if re.match(r'^ {4}runs-on:', l)], ['    runs-on: ubuntu-latest'])

    def test_given_this_repository_when_the_changed_step_is_read_then_it_sets_no_path_filter_because_the_old_push_trigger_had_none(self):
        # a filter here would skip a change to a page or a script that the site needs; the old trigger deployed on any push to main
        self.assertNotIn('PATH_FILTER', CODE)

    def test_given_the_whole_changed_job_when_read_then_the_only_lines_with_an_expression_are_the_four_trusted_ones_and_the_output(self):
        # a run: body continues on later lines, so the lines that hold ${{ }} are listed in full
        self.assertEqual([l for l in self.block() if '${{' in l], [
            '      build: ${{ steps.decide.outputs.build }}',
            '          GH_TOKEN: ${{ github.token }}',
            '          GH_REPO: ${{ github.repository }}',
            '          HEAD_SHA: ${{ github.sha }}',
            '          EVENT_NAME: ${{ github.event_name }}',
        ])

    def test_given_the_workflow_when_read_then_the_default_token_is_read_only_and_each_job_names_its_own_rights(self):
        self.assertRegex(CODE, r'(?m)^permissions:\n {2}contents: read\n')
        validate = job_block(CODE, 'validate')
        self.assertEqual(indented_after(validate, '    permissions:', 6), ['contents: read'])

    def test_given_the_changed_job_when_read_then_it_uses_no_secret(self):
        self.assertNotIn('secrets.', '\n'.join(self.block()))


def nonblank(lines):
    return [l for l in lines if l.strip() != '']


class ExactTextTests(unittest.TestCase):
    """Whole jobs pinned line by line. A key nobody listed (continue-on-error, a step-level if, a `ref:`, another runner, a timeout) fails here, so a job cannot be switched
    off or pointed at another ref while every shorter check above still passes."""

    def test_given_the_workflow_when_searched_then_no_key_that_hides_a_failure_or_changes_the_runner_or_the_ref_appears_anywhere(self):
        for word in ('continue-on-error', 'timeout-minutes', 'defaults:', 'self-hosted', 'ref:', 'if: false', 'if: true', 'matrix', 'workflow_call'):
            self.assertNotIn(word, CODE, word)

    def test_given_the_file_when_read_then_its_top_level_keys_are_exactly_the_ones_pinned(self):
        # an extra top-level key (env, defaults, run-name) or a job the readers cannot see would sit outside every pinned block
        self.assertEqual([m.group(1) for m in re.finditer(r'(?m)^([A-Za-z_-]+):', CODE)], ['name', 'on', 'permissions', 'concurrency', 'jobs'])
        self.assertEqual(CODE.split('\n')[0], 'name: Deploy DDOSoft Website to GitHub Pages')

    def test_given_a_job_the_reader_cannot_parse_when_listed_then_the_reader_raises_instead_of_skipping_it(self):
        base = 'jobs:\n  a:\n    runs-on: x\n'
        for extra in ('  b: # note\n    runs-on: x\n', '  b: {runs-on: x}\n', '  "b":\n    runs-on: x\n', ' b:\n    runs-on: x\n'):
            with self.subTest(extra):
                with self.assertRaises(AssertionError):
                    jobs_of(base + extra)

    def test_given_the_top_of_the_file_when_read_then_the_default_token_is_exactly_read_only_and_the_concurrency_block_is_exact(self):
        top = CODE.split('\njobs:')[0].split('\n')
        at = top.index('permissions:')
        self.assertEqual(top[at:at + 2], ['permissions:', '  contents: read'])
        self.assertNotRegex(top[at + 2], r'^ ', 'a second permission was added to the default token')
        at = top.index('concurrency:')
        self.assertEqual(top[at:at + 3], ['concurrency:', "  group: ddosoft-com-deploy-${{ github.ref == 'refs/heads/main' && 'main' || github.ref }}", '  cancel-in-progress: false'])

    def test_given_the_validate_job_when_read_then_it_is_exactly_these_lines(self):
        self.assertEqual(nonblank(job_block(CODE, 'validate')), [
            '    runs-on: ubuntu-latest',
            '    needs: changed',
            f'    if: ({RULE}) && {BUILD}',
            '    permissions:',
            '      contents: read',
            '    steps:',
            '      - name: Checkout',
            '        uses: actions/checkout@v4',
            '      - name: Validate site',
            '        run: python3 scripts/validate-site.py',
            '      - name: Check the deploy workflow and its change check',
            '        run: python3 scripts/test-ci.py',
        ])

    def test_given_the_deploy_job_when_read_then_it_is_exactly_these_lines(self):
        self.assertEqual(nonblank(job_block(CODE, 'deploy')), [
            '    needs: [changed, validate]',
            f'    if: {BUILD} && {MAIN_ONLY}',
            '    runs-on: ubuntu-latest',
            '    permissions:',
            '      contents: read',
            '      pages: write',
            '      id-token: write',
            '    environment:',
            '      name: github-pages',
            '      url: ${{ steps.deployment.outputs.page_url }}',
            '    steps:',
            '      - name: Checkout',
            '        uses: actions/checkout@v4',
            '      - name: Setup Pages',
            '        uses: actions/configure-pages@v4',
            '      - name: Upload artifact',
            '        uses: actions/upload-pages-artifact@v3',
            '        with:',
            "          path: '.'",
            '      - name: Deploy to GitHub Pages',
            '        id: deployment',
            '        uses: actions/deploy-pages@v4',
        ])

    def test_given_the_changed_job_when_read_then_it_is_exactly_these_lines_apart_from_the_pinned_checkout_comment(self):
        lines = nonblank(job_block(CODE, 'changed'))
        # actions/checkout v4.4.0, checked against the tag with `gh api repos/actions/checkout/git/matching-refs/tags/v4.4.0`
        self.assertEqual(lines[8], '      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0')
        lines[8] = '      - uses: actions/checkout@<pinned>'
        self.assertEqual(lines, [
            '    runs-on: ubuntu-latest',
            f'    if: {RULE}',
            '    permissions:',
            '      actions: read',
            '      contents: read',
            '    outputs:',
            '      build: ${{ steps.decide.outputs.build }}',
            '    steps:',
            '      - uses: actions/checkout@<pinned>',
            '        with:',
            '          sparse-checkout: scripts/ci',
            '          persist-credentials: false',
            '      - name: Decide whether main has something new',
            '        id: decide',
            '        env:',
            '          GH_TOKEN: ${{ github.token }}',
            '          GH_REPO: ${{ github.repository }}',
            '          WORKFLOW_FILE: deploy.yml',
            '          HEAD_SHA: ${{ github.sha }}',
            '          EVENT_NAME: ${{ github.event_name }}',
            '        run: bash scripts/ci/changed-since-last-run.sh',
        ])


class DocumentTests(unittest.TestCase):
    """The owner reads README.md and CLAUDE.md to learn when a merge goes live, so the sentences that say it are pinned to what the workflow does."""
    README = (ROOT / 'README.md').read_text(encoding='utf-8')
    CLAUDE = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')

    def test_given_the_readme_when_read_then_it_names_the_hour_the_dispatch_command_and_that_the_run_is_not_a_release_gate(self):
        for sentence in ('At 03:00 Türkiye time', 'gh workflow run deploy.yml --ref main', 'a merge to `main` is live within minutes', 'it is not a release gate'):
            self.assertIn(sentence, self.README)

    def test_given_claude_md_when_read_then_it_states_the_cron_the_missing_push_trigger_the_pages_source_and_the_draft_rule(self):
        for sentence in (
            '(`0 0 * * *`, which is 03:00 Türkiye time',
            'It has no `push` trigger',
            'The same command with another `--ref` validates only',
            'prints `legacy`',
            'a merge to main is live within minutes',
            'is not a release gate',
            'There is no `PATH_FILTER`',
            'a pull request that is still a draft starts no job',
            'gh workflow run deploy.yml --ref main',
            '`gh workflow enable deploy.yml`',
            '60 days',
        ):
            self.assertIn(sentence, self.CLAUDE)
        self.assertNotIn('`deploy` runs only on push to `main`', self.CLAUDE)


class ValidateJobTests(unittest.TestCase):
    def test_given_the_validate_job_when_read_then_it_runs_the_site_checks_and_this_file_in_that_order(self):
        runs = [l.strip() for l in job_block(CODE, 'validate') if re.match(r'^ {8}run:', l)]
        self.assertEqual(runs, ['run: python3 scripts/validate-site.py', 'run: python3 scripts/test-ci.py'])

    def test_given_the_script_when_looked_for_then_it_exists_and_is_where_the_sparse_checkout_reads_it(self):
        self.assertTrue(SCRIPT.is_file(), 'scripts/ci/changed-since-last-run.sh is missing')


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------------
# The script, run for real. `gh` is a stand-in that records every call and prints what the real one prints after `--jq`; it refuses what the real one refuses (no token, an
# unknown call) so a wrong call is an error and not a lucky answer. It cannot check the jq filters, so the checks pin the filter text.
REPO = 'abkulakli/ddosoft.com'
HEAD = '1234567890abcdef1234567890abcdef12345678'
BASE = 'fedcba0987654321fedcba0987654321fedcba09'
RUNS_CALL = (f'api repos/{REPO}/actions/workflows/{WORKFLOW_FILE}/runs?branch=main&status=success&per_page=10 '
             '--jq [.workflow_runs[] | select(.event != "pull_request")][0].head_sha // empty')
COMPARE_CALL = (f'api repos/{REPO}/compare/{BASE}...{HEAD} '
                '--jq .status, ((.files // [])[] | .filename, (.previous_filename // empty))')

FAKE_GH = r'''#!/usr/bin/env bash
printf '%s\n' "$*" >> "$FAKE_GH_LOG"
if [ -z "${GH_TOKEN:-}" ]; then echo "gh: To use GitHub CLI in automation, set the GH_TOKEN environment variable." >&2; exit 4; fi
if [ "$#" -ne 4 ] || [ "$1" != "api" ] || [ "$3" != "--jq" ]; then echo "fake gh: unexpected call: $*" >&2; exit 99; fi
case "$2" in
  "repos/$FAKE_REPO/actions/workflows/$FAKE_WORKFLOW/runs?"*)
    if [ -n "${FAKE_RUNS_FAIL:-}" ]; then echo '{"message":"Server Error","status":"500"}'; echo "gh: HTTP 500" >&2; exit 1; fi
    if [ -n "${FAKE_RUNS_OUT:-}" ]; then printf '%s\n' "$FAKE_RUNS_OUT"; fi ;;
  "repos/$FAKE_REPO/compare/"*)
    if [ -n "${FAKE_COMPARE_FAIL:-}" ]; then echo '{"message":"Not Found","status":"404"}'; echo "gh: HTTP 404" >&2; exit 1; fi
    if [ -n "${FAKE_COMPARE_OUT:-}" ]; then printf '%s\n' "$FAKE_COMPARE_OUT"; fi ;;
  *) echo "fake gh: unexpected endpoint: $2" >&2; exit 99 ;;
esac
'''

SCHEDULE_ENV = {'EVENT_NAME': 'schedule', 'HEAD_SHA': HEAD, 'GH_REPO': REPO, 'WORKFLOW_FILE': WORKFLOW_FILE}


def ahead(*names):
    """What the fake prints for a compare whose head is ahead of the base: the status on the first line, then the names."""
    return '\n'.join(['ahead', *names])


class Result:
    def __init__(self, status, stdout, stderr, output, calls, summary, directory):
        self.status = status
        self.stdout = stdout
        self.stderr = stderr
        self.output = output          # what the script wrote to GITHUB_OUTPUT
        self.calls = calls            # every call to gh, one argument line each
        self.summary = summary        # what it appended to the run summary, or None when GITHUB_STEP_SUMMARY was not set
        self.directory = directory    # the folder the script ran in, to look for files a planted value could create

    def decision_lines(self):
        return [l for l in self.stdout.split('\n') if l.startswith('changed-since-last-run:')]


class ScriptCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='ddosoft-changed-')
        cls.sandbox = Path(cls._tmp.name)
        gh = cls.sandbox / 'gh'
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        cls.counter = 0

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def run_script(self, **overrides):
        """Runs the script in its own folder with the fake gh first on PATH; a key set to None is left out of the environment."""
        type(self).counter += 1
        directory = self.sandbox / f'run-{type(self).counter}'
        directory.mkdir()
        out, summary, log = directory / 'github_output', directory / 'github_summary', directory / 'gh.log'
        out.write_text('')
        summary.write_text('')
        env = {
            'PATH': f"{self.sandbox}:{os.environ.get('PATH', '')}",
            'HOME': str(directory),
            'GH_TOKEN': 'token-for-the-fake',
            'GITHUB_OUTPUT': str(out),
            'GITHUB_STEP_SUMMARY': str(summary),
            'FAKE_GH_LOG': str(log),
            'FAKE_REPO': REPO,
            'FAKE_WORKFLOW': WORKFLOW_FILE,
            **SCHEDULE_ENV,
            **overrides,
        }
        env = {k: v for k, v in env.items() if v is not None}
        done = subprocess.run(['bash', str(SCRIPT)], env=env, cwd=directory, capture_output=True, text=True, timeout=20)

        def read(path):
            return path.read_text() if path.exists() else ''

        return Result(done.returncode, done.stdout, done.stderr, read(out), [l for l in read(log).split('\n') if l != ''],
                      None if env.get('GITHUB_STEP_SUMMARY') is None else read(summary), directory)


class NotAScheduleTests(ScriptCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'scripts/ci/changed-since-last-run.sh is missing')

    def test_given_a_non_schedule_event_when_decided_then_build_is_true_and_the_api_is_never_asked(self):
        for event in ('workflow_dispatch', 'pull_request', 'push'):
            with self.subTest(event):
                r = self.run_script(EVENT_NAME=event)
                self.assertEqual(r.status, 0)
                self.assertEqual(r.output, 'build=true\n')
                self.assertEqual(r.calls, [])
                self.assertEqual(len(r.decision_lines()), 1)


class ScheduleTests(ScriptCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'scripts/ci/changed-since-last-run.sh is missing')

    def test_given_no_successful_run_before_when_decided_then_build_is_true_and_the_list_call_is_the_pinned_one(self):
        r = self.run_script(FAKE_RUNS_OUT='')
        self.assertEqual((r.status, r.output, r.calls), (0, 'build=true\n', [RUNS_CALL]))
        self.assertRegex(r.decision_lines()[0], r'no earlier successful run')

    def test_given_the_last_successful_run_is_this_commit_when_decided_then_build_is_false_and_no_diff_is_asked_for(self):
        r = self.run_script(FAKE_RUNS_OUT=HEAD)
        self.assertEqual((r.status, r.output, r.calls), (0, 'build=false\n', [RUNS_CALL]))
        self.assertEqual(r.decision_lines(), [f'changed-since-last-run: build=false (nothing new on main since {HEAD}, the last successful run)'])

    def test_given_the_last_successful_run_is_an_older_commit_and_a_file_changed_when_decided_then_build_is_true_and_the_compare_call_is_the_pinned_one(self):
        r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=ahead('index.html'))
        self.assertEqual((r.status, r.output, r.calls), (0, 'build=true\n', [RUNS_CALL, COMPARE_CALL]))
        self.assertRegex(r.decision_lines()[0], r'changed since')

    def test_given_the_two_commits_differ_but_no_file_does_when_decided_then_build_is_false(self):
        # an empty commit, or a change and its revert: the tree that is live is the one already deployed
        r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=ahead())
        self.assertEqual((r.output, r.calls), ('build=false\n', [RUNS_CALL, COMPARE_CALL]))
        self.assertRegex(r.decision_lines()[0], r'no file differs')

    def test_given_the_list_call_fails_when_decided_then_build_is_true_and_the_line_says_why(self):
        r = self.run_script(FAKE_RUNS_FAIL='1')
        self.assertEqual((r.status, r.output, r.calls), (0, 'build=true\n', [RUNS_CALL]))
        self.assertRegex(r.decision_lines()[0], r'could not read the last successful run')

    def test_given_the_token_is_missing_when_decided_then_gh_refuses_and_the_run_builds_anyway(self):
        r = self.run_script(GH_TOKEN=None, FAKE_RUNS_OUT=HEAD)
        self.assertEqual(r.output, 'build=true\n')
        self.assertRegex(r.decision_lines()[0], r'could not read the last successful run')

    def test_given_the_compare_call_fails_when_decided_then_build_is_true_and_the_line_says_why(self):
        # the base commit is gone after a history rewrite, or the API is down
        r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_FAIL='1')
        self.assertEqual((r.status, r.output, r.calls), (0, 'build=true\n', [RUNS_CALL, COMPARE_CALL]))
        self.assertRegex(r.decision_lines()[0], r'could not compare')

    def test_given_the_api_answers_something_that_is_not_a_commit_id_when_decided_then_build_is_true_and_it_is_not_put_in_a_url(self):
        for answer in ('not-a-sha', BASE + '0', BASE + 'x', BASE.upper(), '../../etc', BASE[:39], 'null', f'{BASE}\n{HEAD}'):
            with self.subTest(answer):
                r = self.run_script(FAKE_RUNS_OUT=answer)
                self.assertEqual((r.output, r.calls), ('build=true\n', [RUNS_CALL]))
                self.assertRegex(r.decision_lines()[0], r'not a commit id')

    def test_given_a_last_run_that_shares_only_the_first_seven_characters_with_this_commit_when_decided_then_the_diff_is_asked_for(self):
        near = HEAD[:7] + BASE[7:]
        r = self.run_script(FAKE_RUNS_OUT=near, FAKE_COMPARE_OUT=ahead('index.html'))
        self.assertEqual(len(r.calls), 2)
        self.assertIn(f'/compare/{near}...{HEAD}', r.calls[1])
        self.assertEqual(r.output, 'build=true\n')

    def test_given_this_commit_is_not_a_commit_id_when_decided_then_build_is_true_and_gh_is_not_called(self):
        r = self.run_script(HEAD_SHA='main')
        self.assertEqual((r.output, r.calls), ('build=true\n', []))

    def test_given_a_compare_that_is_not_ahead_when_decided_then_build_is_true_whatever_files_it_lists(self):
        # behind or diverged: main was reset or an old run is repeated, and the file list does not show what was dropped
        for status in ('behind', 'diverged', 'identical', 'something-new'):
            with self.subTest(status):
                r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=f'{status}\ndocs/a.md', PATH_FILTER='src/**')
                self.assertEqual((r.status, r.output), (0, 'build=true\n'))
                self.assertRegex(r.decision_lines()[0], r'ahead')

    def test_given_a_compare_with_no_answer_at_all_when_decided_then_build_is_true(self):
        self.assertEqual(self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT='').output, 'build=true\n')


class FileLimitTests(ScriptCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'scripts/ci/changed-since-last-run.sh is missing')

    @staticmethod
    def files(n):
        # a rename adds the old name as a second line, so the count is of names, which is the safe way round: 150 renames already count as 300
        return ahead(*[f'docs/file-{i}.md' for i in range(n)])

    def test_given_300_changed_files_and_a_filter_none_of_them_matches_when_decided_then_build_is_true(self):
        r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=self.files(300), PATH_FILTER='src/**')
        self.assertEqual(r.output, 'build=true\n')
        self.assertRegex(r.decision_lines()[0], r'300 or more')

    def test_given_299_names_and_a_blank_line_between_them_when_decided_then_the_blank_line_is_not_counted(self):
        names = self.files(299).split('\n')
        names.insert(100, '')
        self.assertEqual(self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT='\n'.join(names), PATH_FILTER='src/**').output, 'build=false\n')

    def test_given_299_changed_files_and_a_filter_none_of_them_matches_when_decided_then_build_is_false(self):
        self.assertEqual(self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=self.files(299), PATH_FILTER='src/**').output, 'build=false\n')


PATH_FILTER_TABLE = [
    ('one file under the folder matches', 'src/**', ['docs/a.md', 'src/core/a.ts'], True),
    ('no file under the folder', 'src/**', ['docs/a.md', 'README.md'], False),
    ('a star stays inside one folder: it does not match a deeper file', 'src/*.ts', ['src/core/a.ts'], False),
    ('a star matches inside one folder', 'src/*.ts', ['src/a.ts'], True),
    ('a double star matches across folders', '**.md', ['docs/specs/a.md'], True),
    ('a double star then a slash also matches the root', '**/*.ts', ['x.ts'], True),
    ('a double star then a slash matches a deep file', '**/*.ts', ['a/b/x.ts'], True),
    ('a dot is a dot and not any character', 'src/a.ts', ['src/aXts'], False),
    ('parentheses and a dollar in a file name are literal', 'src/a(b)$.ts', ['src/a(b)$.ts'], True),
    ('a pattern must match from the start of the path', 'src/**', ['lib/src/a.ts'], False),
    ('a pattern must match to the end of the path', 'src/a.ts', ['src/a.tsx'], False),
    ('a pipe is literal and not an alternative', 'src/a|b.ts', ['src/a.ts'], False),
    ('braces are literal and not a repeat count', 'src/a{2}.ts', ['src/aa.ts'], False),
    ('a caret in a file name is literal', 'src/^a.ts', ['src/^a.ts'], True),
    ('a backslash in a file name is literal', 'src/a\\b.ts', ['src/a\\b.ts'], True),
    ('a question mark makes the character before it optional', 'src/ab?.ts', ['src/a.ts'], True),
    ('a plus sign repeats the character before it', 'src/a+.ts', ['src/aaa.ts'], True),
    ('a plus sign needs at least one', 'src/ba+.ts', ['src/b.ts'], False),
    ('a range in brackets matches a character in it', 'src/[a-c].ts', ['src/b.ts'], True),
    ('a range in brackets does not match a character outside it', 'src/[a-c].ts', ['src/d.ts'], False),
    ('patterns are case sensitive', 'SRC/**', ['src/a.ts'], False),
    ('a later exclusion removes the files it matches', 'src/**\n!src/**/*.test.ts', ['src/core/a.test.ts'], False),
    ('an exclusion leaves the other files in', 'src/**\n!src/**/*.test.ts', ['src/core/a.test.ts', 'src/core/b.ts'], True),
    ('a positive pattern after an exclusion puts the file back', '!src/gen/**\nsrc/**', ['src/gen/x.ts'], True),
    ('only exclusions mean every file except those', '!docs/**', ['docs/a.md'], False),
    ('only exclusions leave the other files in', '!docs/**', ['docs/a.md', 'src/a.ts'], True),
    ('blank lines and spaces around a pattern are ignored', '\n  src/**  \n\n', ['src/a.ts'], True),
    ('a renamed file counts under its old name too', 'src/**', ['lib/a.ts', 'src/a.ts'], True),
    ('tabs and carriage returns around a pattern are ignored', '\tsrc/**\r\n', ['src/a.ts'], True),
    ('an empty filter counts any file', '', ['anything/at/all.bin'], True),
]


class PathFilterTests(ScriptCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'scripts/ci/changed-since-last-run.sh is missing')

    def test_given_each_filter_and_file_list_when_decided_then_the_answer_follows_the_way_paths_is_read(self):
        for name, pattern, changed, expected in PATH_FILTER_TABLE:
            with self.subTest(name):
                r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=ahead(*changed), PATH_FILTER=pattern)
                self.assertEqual(r.status, 0)
                self.assertEqual(r.output, f'build={str(expected).lower()}\n')

    def test_given_a_filter_that_is_not_a_valid_pattern_when_decided_then_build_is_true(self):
        r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=ahead('docs/a.md'), PATH_FILTER='src/[')
        self.assertEqual((r.status, r.output), (0, 'build=true\n'))
        self.assertRegex(r.decision_lines()[0], r'pattern')


class InputHandlingTests(ScriptCase):
    def setUp(self):
        self.assertTrue(SCRIPT.is_file(), 'scripts/ci/changed-since-last-run.sh is missing')

    def test_given_an_input_is_missing_when_run_then_it_stops_with_an_error_naming_it_and_writes_no_answer(self):
        for name in ('GH_REPO', 'WORKFLOW_FILE', 'HEAD_SHA', 'EVENT_NAME', 'GITHUB_OUTPUT'):
            with self.subTest(name):
                r = self.run_script(**{name: None, 'FAKE_RUNS_OUT': BASE})
                self.assertNotEqual(r.status, 0)
                self.assertIn(name, r.stderr)
                self.assertEqual(r.output, '')

    def test_given_an_input_is_set_but_empty_when_run_then_it_stops_with_an_error(self):
        for name in ('GH_REPO', 'WORKFLOW_FILE', 'HEAD_SHA', 'EVENT_NAME'):
            with self.subTest(name):
                r = self.run_script(**{name: '', 'FAKE_RUNS_OUT': BASE})
                self.assertNotEqual(r.status, 0)
                self.assertEqual(r.output, '')

    def test_given_shell_syntax_in_the_workflow_file_the_repository_or_the_filter_when_run_then_none_of_it_is_executed(self):
        for name, value in (
            ('WORKFLOW_FILE', 'deploy.yml; touch planted'),
            ('GH_REPO', 'abkulakli/x$(touch planted)'),
            ('PATH_FILTER', 'src/$(touch planted)\n`touch planted`\n"; touch planted; "'),
        ):
            with self.subTest(name):
                r = self.run_script(**{name: value, 'FAKE_RUNS_OUT': BASE, 'FAKE_COMPARE_OUT': ahead('src/a.ts')})
                self.assertFalse((r.directory / 'planted').exists())
                self.assertIn(r.output, ('build=true\n', 'build=false\n'))

    def test_given_file_names_with_shell_syntax_quotes_and_non_ascii_letters_when_run_then_none_of_it_is_executed_and_the_filter_still_sees_the_names(self):
        names = ['src/$(touch planted).ts', 'src/`touch planted`.ts', 'src/"; touch planted; ".ts', "src/it's.ts", 'src/çalışma-ğüşıöç.ts']
        for pattern in ('src/**', 'docs/**'):
            with self.subTest(pattern):
                r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=ahead(*names), PATH_FILTER=pattern)
                self.assertFalse((r.directory / 'planted').exists())
                self.assertEqual(r.output, 'build=true\n' if pattern == 'src/**' else 'build=false\n')

    def test_given_a_scheduled_run_when_decided_then_exactly_one_line_says_what_was_decided_and_the_run_summary_carries_it(self):
        r = self.run_script(FAKE_RUNS_OUT=HEAD)
        self.assertEqual(len(r.decision_lines()), 1)
        self.assertIn(r.decision_lines()[0].replace('changed-since-last-run: ', ''), r.summary)

    def test_given_no_run_summary_file_when_decided_then_the_script_still_writes_the_answer(self):
        r = self.run_script(FAKE_RUNS_OUT=HEAD, GITHUB_STEP_SUMMARY=None)
        self.assertEqual((r.status, r.output, r.summary), (0, 'build=false\n', None))

    def test_given_a_scheduled_run_when_decided_then_the_token_is_not_printed(self):
        r = self.run_script(FAKE_RUNS_OUT=BASE, FAKE_COMPARE_OUT=ahead('index.html'))
        self.assertEqual(r.output, 'build=true\n')
        self.assertNotIn('token-for-the-fake', r.stdout + r.stderr + (r.summary or ''))


if __name__ == '__main__':
    unittest.main(verbosity=1)
