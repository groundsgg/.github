import re
import unittest
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).parents[1] / '.github/workflows/docker-gradle-build-push.yml'


def resolve(value, context):
    if not isinstance(value, str):
        return value
    def expression(match):
        source = match.group(1).strip()
        source = re.sub(r'\b(?:github|inputs|steps|env|runner)\.[\w.-]+', lambda field: repr(context[field[0]]), source)
        # GitHub's format('{0}', x); evaluated as Python's str.format.
        source = re.sub(r'\bformat\(', 'str.format(', source)
        source = source.replace('&&', ' and ').replace('||', ' or ')
        source = re.sub(r'!(?!=)', ' not ', source)
        source = re.sub(r'\bstartsWith\(', 'starts_with(', source)
        starts_with = lambda text, prefix: str(text).startswith(prefix)
        return str(eval('(' + source + ')', {'__builtins__': {}, 'str': str, 'starts_with': starts_with}, {}))
    return re.sub(r'\$\{\{(.*?)\}\}', expression, value, flags=re.DOTALL)


class DockerWorkflowTest(unittest.TestCase):
    def test_native_tests_can_only_be_delegated_on_opted_in_prs(self):
        path = WORKFLOW.parent / "native-gradle-build-push.yml"
        workflow = yaml.safe_load(path.read_text())
        inputs = workflow[True]["workflow_call"]["inputs"]
        self.assertIs(inputs["pr-tests-in-ci"]["default"], False)
        steps = {step.get("name"): step for step in workflow["jobs"]["native-build"]["steps"]}
        for event in ("pull_request", "push", "workflow_dispatch"):
            for delegated in (False, True):
                with self.subTest(event=event, delegated=delegated):
                    context = {"github.event_name": event, "inputs.pr-tests-in-ci": delegated,
                               "runner.name": "GitHub Actions", "runner.environment": "github-hosted",
                               "steps.native.outputs.bake": "", "steps.worker.outcome": "skipped",
                               "inputs.jvm-contract-image": False, "inputs.verify-command": "python3 ci/verify-native.py"}
                    active = [name for name, step in steps.items()
                              if "if" not in step or step["if"] == "always()" or
                              resolve("${{ " + step["if"] + " }}", context) == "True"]
                    self.assertEqual("Unit tests" in active, event != "pull_request" or not delegated)
                    self.assertEqual("Publish verified native images" in active, event != "pull_request")
                    for name in ("Immutable build identity", "Build native runtime targets",
                                 "Verify native binaries and image identity", "Packaged-image contracts"):
                        self.assertIn(name, active)

    def test_native_cache_policy(self):
        path = WORKFLOW.parent / "native-gradle-build-push.yml"
        workflow = yaml.safe_load(path.read_text())
        for option in ("native-layer-cache", "jvm-contract-image"):
            self.assertIs(workflow[True]["workflow_call"]["inputs"][option]["default"], False)
        steps = {step.get("name"): step for step in workflow["jobs"]["native-build"]["steps"]}
        build = steps["Build native runtime targets"]["env"]
        worker = steps["Load JVM contract image"]
        self.assertNotIn("cache-to", worker["with"])
        self.assertTrue(worker["with"]["load"])
        self.assertTrue(steps["Load cached native targets"]["with"]["load"])
        for event, ref in [("pull_request", "refs/pull/1/merge"), ("push", "refs/heads/main"),
                           ("push", "refs/tags/v1"), ("workflow_dispatch", "refs/heads/main")]:
            for runner in ("github-hosted", "self-hosted"):
                context = {"github.event_name": event, "github.ref": ref, "runner.environment": runner,
                           "github.event.repository.default_branch": "main", "inputs.native-layer-cache": True,
                           "inputs.jvm-contract-image": True, "inputs.verify-command": "verify"}
                self.assertEqual(resolve(build["CACHE_NATIVE"], context), str(runner == "github-hosted"))
                self.assertEqual(resolve(build["SAVE_NATIVE"], context),
                                 str(event == "push" and ref == "refs/heads/main"))
                self.assertEqual(resolve("${{ " + worker["if"] + " }}", context),
                                 str(runner == "github-hosted" and event == "pull_request"))

    def test_version_shortcut_only_for_opted_in_pr_images(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        inputs = workflow[True]['workflow_call']['inputs']
        self.assertIs(inputs['pr-unversioned']['default'], False)
        self.assertIs(inputs['pr-local-snapshot']['default'], False)
        steps = {step.get('name'): step for step in workflow['jobs']['docker-build-push']['steps']}
        labels = steps['Extract metadata']['with']['labels']
        version = next(line for line in labels.splitlines()
                       if line.startswith('org.opencontainers.image.version='))
        for event in ('pull_request', 'push', 'workflow_dispatch'):
            for snapshot, unversioned, label in (
                (False, False, None),
                (True, False, 'local-SNAPSHOT'),
                (False, True, 'unspecified'),
                (True, True, 'local-SNAPSHOT'),
            ):
                with self.subTest(event=event, snapshot=snapshot, unversioned=unversioned):
                    shortcut = label is not None and event == 'pull_request'
                    context = {'github.event_name': event, 'inputs.pr-local-snapshot': snapshot,
                               'inputs.pr-unversioned': unversioned,
                               'steps.gradle_version.outputs.value': '' if shortcut else '2.3.4-rc1'}
                    for name in ('Set up Java', 'Configure GitHub Packages credentials',
                                 'Read Gradle project version'):
                        condition = steps[name]['if']
                        self.assertEqual(resolve('${{ ' + condition + ' }}', context), str(not shortcut))
                    expected = label if shortcut else '2.3.4-rc1'
                    self.assertEqual(resolve(version, context), 'org.opencontainers.image.version=' + expected)
        self.assertNotIn('if', steps['Use the Maven mirror'])

    def test_preview_builder_retains_signing_and_pr_isolated_cache(self):
        workflow = yaml.safe_load((WORKFLOW.parent / 'platform-test-preview.yml').read_text())
        build = workflow['jobs']['build']
        steps = build['steps']
        self.assertFalse(any('useblacksmith/' in step.get('uses', '') for step in steps))
        builder_index = next(i for i, step in enumerate(steps) if 'setup-buildx-action' in step.get('uses', ''))
        auth_index = next(i for i, step in enumerate(steps) if step.get('name') == 'Prepare Docker auth config')
        self.assertLess(auth_index, builder_index, 'DOCKER_CONFIG relocation must precede builder setup')
        image = next(step for step in steps if step.get('id') == 'build')
        self.assertIn('docker/build-push-action', image['uses'])
        self.assertTrue(image['with']['push'])
        self.assertEqual(image['with']['platforms'], 'linux/amd64')
        context = {'github.repository': 'groundsgg/plugin-social', 'github.event.pull_request.number': 123}
        self.assertEqual(resolve(image['with']['cache-to'], context), 'type=gha,scope=groundsgg/plugin-social-preview-123-amd64,mode=max')
        signing = next(step for step in steps if step.get('name') == 'Sign image')
        self.assertIn('steps.build.outputs.digest', signing['run'])
        self.assertEqual(build['if'], "github.event.action != 'closed'")

    def test_image_builds_upload_no_workflow_artifacts(self):
        """Artifact storage runs out with the Actions budget; a pushed image must not fail on it."""
        for name, job_name in [('docker-gradle-build-push.yml', 'docker-build-push'), ('platform-test-preview.yml', 'build')]:
            with self.subTest(workflow=name):
                job = yaml.safe_load((WORKFLOW.parent / name).read_text())['jobs'][job_name]
                self.assertIs(job['env']['DOCKER_BUILD_RECORD_UPLOAD'], False)
                for step in job['steps']:
                    self.assertNotIn('upload-artifact', step.get('uses', ''))
                    self.assertNotIn('sbom-action', step.get('uses', ''))
        job = yaml.safe_load(WORKFLOW.read_text())['jobs']['docker-build-push']
        push = next(step for step in job['steps'] if step.get('name') == 'Build and push image')
        self.assertIs(push['with']['sbom'], True)

    def test_build_and_cache_contract_for_public_and_private_events(self):
        job = yaml.safe_load(WORKFLOW.read_text())['jobs']['docker-build-push']
        for visibility in ['public', 'private']:
            for event in ['pull_request', 'push']:
                with self.subTest(visibility=visibility, event=event):
                    context = {
                        'github.event.repository.visibility': visibility,
                        'github.event.repository.name': 'plugin-notifications',
                        'github.event_name': event,
                        'github.repository': 'groundsgg/plugin-notifications',
                        'github.run_id': 42,
                        'inputs.pr-local-snapshot': False,
                        'inputs.pr-unversioned': False,
                        'inputs.runner': '',
                        'runner.name': 'runs-on--i-0abc' if visibility == 'private' else 'GitHub Actions 7',
                        'runner.environment': 'self-hosted' if visibility == 'private' else 'github-hosted',
                    }
                    active = [step for step in job['steps'] if resolve('${{ ' + step['if'] + ' }}' if 'if' in step else True, context) not in ['False', False]]
                    builders = [step for step in active if 'setup-buildx-action' in step.get('uses', '')]
                    self.assertEqual(len(builders), 1, 'every event needs a local Buildx builder')
                    self.assertFalse(any('useblacksmith/' in step.get('uses', '') for step in active))
                    builds = [step for step in active if 'build-push-action' in step.get('uses', '')]
                    self.assertTrue(builds)
                    for step in builds:
                        options = step['with']
                        self.assertEqual(options['platforms'], 'linux/amd64')
                        self.assertIn('github_token=', options['secrets'])
                        # Where the cache lives is decided at run time by "Resolve layer cache".
                        self.assertEqual(options['cache-from'], '${{ steps.layer_cache.outputs.from }}')
                    pushes = [step for step in builds if step['with'].get('push') is True]
                    cache_writes = [step for step in builds if step['with'].get('cache-to')]
                    if event == 'pull_request':
                        self.assertEqual(pushes, [])
                        self.assertEqual(cache_writes, [])
                        self.assertTrue(any(step['with'].get('load') for step in builds))
                    else:
                        self.assertEqual(len(pushes), 1)
                        self.assertEqual(len(cache_writes), 1)
                        self.assertEqual(cache_writes[0]['with']['cache-to'], '${{ steps.layer_cache.outputs.to }}')
                    runner = resolve(job['runs-on'], context).strip()
                    if visibility == 'public':
                        self.assertEqual(runner, 'ubuntu-24.04')
                    else:
                        self.assertTrue(runner.startswith('runs-on=42/'), runner)
                    expected_budget = 30 if visibility == 'public' else 60
                    self.assertEqual(int(resolve(job['timeout-minutes'], context)), expected_budget)

    def run_layer_cache(self, **env):
        """Run the "Resolve layer cache" script the way the runner would and return its outputs."""
        import os
        import subprocess
        import tempfile
        job = yaml.safe_load(WORKFLOW.read_text())['jobs']['docker-build-push']
        script = next(step for step in job['steps'] if step.get('id') == 'layer_cache')['run']
        with tempfile.NamedTemporaryFile('r', suffix='.out') as output:
            base = {'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': output.name,
                    'GITHUB_REPOSITORY': 'groundsgg/plugin-match'}
            subprocess.run(['bash', '-c', script], env={**base, **env}, check=True, capture_output=True)
            text = output.read()
        outputs, lines = {}, iter(text.splitlines())
        for line in lines:
            if '<<' in line:
                key, marker = line.split('<<', 1)
                body = []
                for inner in lines:
                    if inner == marker:
                        break
                    body.append(inner)
                outputs[key] = '\n'.join(body).strip()
            else:
                key, _, value = line.partition('=')
                outputs[key] = value
        return outputs

    def test_layer_cache_is_gha_on_hosted_runners(self):
        out = self.run_layer_cache(RUNNER_ENVIRONMENT='github-hosted', BUILDKIT_CACHE_REGISTRY='ignored:5000')
        self.assertEqual(out['from'], 'type=gha,scope=groundsgg/plugin-match-amd64')
        self.assertEqual(out['to'], 'type=gha,scope=groundsgg/plugin-match-amd64,mode=max')
        self.assertEqual(out['buildkitd-config'], '')

    def test_layer_cache_uses_the_registry_a_self_hosted_runner_advertises(self):
        registry = 'build-cache-registry.arc-runners.svc.cluster.local:5000'
        out = self.run_layer_cache(RUNNER_ENVIRONMENT='self-hosted', BUILDKIT_CACHE_REGISTRY=registry)
        ref = registry + '/cache/plugin-match:amd64'
        self.assertEqual(out['from'], 'type=registry,ref=' + ref)
        self.assertEqual(out['to'], 'type=registry,ref=' + ref + ',mode=max,ignore-error=true')
        # BuildKit must be told the registry is plain HTTP, or every cache call fails TLS.
        self.assertIn('[registry."' + registry + '"]', out['buildkitd-config'])
        self.assertIn('http = true', out['buildkitd-config'])

    def test_no_layer_cache_on_a_self_hosted_runner_without_a_registry(self):
        out = self.run_layer_cache(RUNNER_ENVIRONMENT='self-hosted')
        self.assertEqual((out['from'], out['to'], out['buildkitd-config']), ('', '', ''))

    def test_cold_arc_budget_preserves_hosted_override_and_fallback_limits(self):
        job = yaml.safe_load(WORKFLOW.read_text())['jobs']['docker-build-push']
        cases = [
            ('private', '', 'service-moderation', 60),
            ('internal', '', 'service-moderation', 60),
            ('public', '', 'service-moderation', 30),
            ('', '', '', 30),
            ('', '', 'service-moderation', 60),
            ('private', 'ubuntu-24.04', 'service-moderation', 30),
            ('private', 'custom-amd64', 'service-moderation', 30),
            ('public', 'custom-amd64', 'service-moderation', 30),
        ]
        for visibility, runner, name, expected in cases:
            with self.subTest(visibility=visibility, runner=runner, name=name):
                context = {
                    'inputs.runner': runner,
                    'github.event.repository.visibility': visibility,
                    'github.event.repository.name': name,
                }
                budget = int(resolve(job['timeout-minutes'], context))
                self.assertEqual(budget, expected)
                self.assertLessEqual(budget, 60)

    def test_every_central_workflow_routes_private_repos_to_the_shared_pool(self):
        """Public -> GitHub-hosted, private -> grounds-runners, no payload -> hosted amd64.

        The last case matters: hosted arm64 does not exist for private repos, and a
        public repo sent to the self-hosted pool is refused by the org's runner group,
        so either wrong guess queues a job forever.
        """
        checked = 0
        for path in sorted(WORKFLOW.parent.glob('*.yml')):
            jobs = (yaml.safe_load(path.read_text()) or {}).get('jobs', {})
            for name, job in jobs.items():
                runs_on = job.get('runs-on')
                if not isinstance(runs_on, str) or 'runs-on=' not in runs_on:
                    continue
                checked += 1
                base = {'inputs.runner': '', 'github.run_id': 42}
                with self.subTest(workflow=path.name, job=name):
                    private = resolve(runs_on, {**base, 'github.event.repository.visibility': 'private',
                                                'github.event.repository.name': 'plugin-match'}).strip()
                    self.assertTrue(private.startswith('runs-on=42/'), private)
                    public = resolve(runs_on, {**base, 'github.event.repository.visibility': 'public',
                                               'github.event.repository.name': 'service-maps'}).strip()
                    self.assertTrue(public.startswith('ubuntu-24.04'), public)
                    missing = resolve(runs_on, {**base, 'github.event.repository.visibility': '',
                                                'github.event.repository.name': ''}).strip()
                    self.assertEqual(missing, 'ubuntu-24.04')
        self.assertEqual(checked, 11, 'every repo-routed job should target RunsOn')

    def test_gradle_caches_are_used_on_hosted_runners_only(self):
        """From hbr1 the GHA cache stalled at 0 bytes and crawled at ~1 MB/s (2026-09-30).

        A literal `cache: gradle` would send every self-hosted job back through it, so each
        Gradle job must gate setup-java's cache -- and setup-gradle's -- on the runner.
        """
        for name in ['gradle-ci.yml', 'gradle-publish.yml', 'docker-gradle-build-push.yml']:
            job = next(iter(yaml.safe_load((WORKFLOW.parent / name).read_text())['jobs'].values()))
            for step in job['steps']:
                uses, with_ = step.get('uses', ''), step.get('with', {})
                with self.subTest(workflow=name, step=uses):
                    if uses.startswith('actions/setup-java'):
                        self.assertIn('runner.environment', str(with_['cache']))
                        self.assertNotEqual(with_['cache'], 'gradle')
                    if uses.startswith('gradle/actions/setup-gradle'):
                        self.assertIn('runner.environment', str(with_['cache-disabled']))

    def test_release_please_prs_build_no_image(self):
        """Their merge builds the same tree; feature PRs, pushes and tags still build."""
        for name, job_name in [('docker-gradle-build-push.yml', 'docker-build-push'), ('native-gradle-build-push.yml', 'native-build')]:
            job = yaml.safe_load((WORKFLOW.parent / name).read_text())['jobs'][job_name]
            for event, head_ref, head_repo, builds in [
                ('pull_request', 'release-please--branches--main', 'groundsgg/plugin-chat', False),
                ('pull_request', 'release-please--branches--main--components--plugin-chat', 'groundsgg/plugin-chat', False),
                ('pull_request', 'feat/scoped-command-completions', 'groundsgg/plugin-chat', True),
                ('push', '', '', True),
            ]:
                with self.subTest(workflow=name, event=event, head_ref=head_ref):
                    context = {'github.event_name': event, 'github.head_ref': head_ref,
                               'github.event.pull_request.head.repo.full_name': head_repo,
                               'github.repository': 'groundsgg/plugin-chat'}
                    self.assertEqual(resolve('${{ ' + job['if'] + ' }}', context), str(builds))

    def test_runner_override_and_missing_event_payload(self):
        job = yaml.safe_load(WORKFLOW.read_text())['jobs']['docker-build-push']
        context = {'inputs.runner': '', 'github.event.repository.visibility': '', 'github.event.repository.name': '',
                   'github.run_id': 42}
        self.assertEqual(resolve(job['runs-on'], context), 'ubuntu-24.04')
        context['inputs.runner'] = 'custom-amd64'
        self.assertEqual(resolve(job['runs-on'], context), 'custom-amd64')

    def test_sticky_buildkit_state_only_with_the_default_runs_on_label(self):
        """The sticky label, the buildkit mode and a builder kept alive for the snapshot go together."""
        job = yaml.safe_load(WORKFLOW.read_text())['jobs']['docker-build-push']
        action = next(step for step in job['steps'] if step.get('id') == 'runs-on')
        buildx = next(step for step in job['steps'] if 'setup-buildx-action' in step.get('uses', ''))
        self.assertLess(job['steps'].index(action), job['steps'].index(buildx), 'buildkit mode must precede setup-buildx')
        self.assertEqual(buildx['with']['name'], '${{ steps.runs-on.outputs.buildkit-builder }}')
        private = {'inputs.runner': '', 'github.event.repository.visibility': 'private',
                   'github.event.repository.name': 'service-moderation', 'github.run_id': 42,
                   'steps.runs-on.outputs.buildkit-builder': 'runs-on-buildkit'}
        self.assertIn('/sticky=docker:', resolve(job['runs-on'], private))
        self.assertEqual(resolve(action['with']['sticky_cache'], private), 'buildkit')
        self.assertEqual(resolve(buildx['with']['cleanup'], private), 'False')
        override = {**private, 'inputs.runner': 'runs-on=42/cpu=8/ram=32'}
        self.assertEqual(resolve(action['with']['sticky_cache'], override), '')
        self.assertEqual(resolve(buildx['with']['cleanup'], override), 'True')
        hosted = {**private, 'github.event.repository.visibility': 'public', 'steps.runs-on.outputs.buildkit-builder': ''}
        self.assertNotIn('sticky=', resolve(job['runs-on'], hosted))
        self.assertEqual(resolve(buildx['with']['cleanup'], hosted), 'True')


if __name__ == '__main__':
    unittest.main()
