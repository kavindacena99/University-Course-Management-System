"""Stable release automation, packaging, tagging and publication safety tests."""
from copy import deepcopy
from datetime import date
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'infrastructure/scripts'))
import release_pipeline

VERSION = '0.1.0'
TAG = 'v0.1.0'
SHA = 'a' * 64


def run_git(repo, *args):
    return subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True,
                          text=True, encoding='utf-8')


def make_repo(parent):
    repo = Path(parent) / 'repo'
    repo.mkdir()
    run_git(repo, 'init', '-b', 'main')
    run_git(repo, 'config', 'user.email', 'release-test@example.com')
    run_git(repo, 'config', 'user.name', 'Release Test')
    (repo / 'value.txt').write_text('first\n', encoding='utf-8')
    run_git(repo, 'add', 'value.txt')
    run_git(repo, 'commit', '-m', 'first')
    source = run_git(repo, 'rev-parse', 'HEAD').stdout.strip()
    (repo / 'value.txt').write_text('second\n', encoding='utf-8')
    run_git(repo, 'add', 'value.txt')
    run_git(repo, 'commit', '-m', 'second')
    other = run_git(repo, 'rev-parse', 'HEAD').stdout.strip()
    remote = Path(parent) / 'origin.git'
    subprocess.run(['git', 'init', '--bare', str(remote)], check=True, capture_output=True)
    run_git(repo, 'remote', 'add', 'origin', str(remote))
    run_git(repo, 'push', 'origin', 'main')
    return repo, source, other, remote


class PackageFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._temporary.cleanup)
        cls.package = Path(cls._temporary.name) / 'package'
        cls.manifest_path, cls.manifest, _ = release_pipeline.load_stable(VERSION)
        cls.plan = release_pipeline.build_release_plan(VERSION)
        release_pipeline.build_package(VERSION, cls.package)

    def copy_package(self):
        parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, parent, True)
        target = parent / 'package'
        shutil.copytree(self.package, target)
        return target

    def test_stable_plan_and_package_are_complete(self):
        self.assertEqual(self.plan['source_commit'], self.manifest['source_commit'])
        self.assertEqual(self.plan['version'], VERSION)
        self.assertEqual(set(path.name for path in self.package.iterdir()),
                         set(release_pipeline.PACKAGE_FILES))
        evidence = release_pipeline.verify_package(VERSION, self.package)
        self.assertEqual(evidence['release']['source_commit'], self.manifest['source_commit'])
        self.assertEqual(evidence['release']['manifest_sha256'], self.plan['manifest_sha256'])
        self.assertEqual(len(evidence['images']), 9)
        self.assertTrue(evidence['not_a_deployment'])

    def test_package_is_deterministic(self):
        with tempfile.TemporaryDirectory() as temporary:
            second = Path(temporary) / 'package'
            release_pipeline.build_package(VERSION, second)
            for name in sorted(release_pipeline.PACKAGE_FILES):
                with self.subTest(name=name):
                    self.assertEqual((self.package / name).read_bytes(),
                                     (second / name).read_bytes())

    def test_package_tampering_is_detected(self):
        cases = {
            'notes': lambda package: (package / 'RELEASE_NOTES.md').write_text(
                (package / 'RELEASE_NOTES.md').read_text(encoding='utf-8') + 'tampered\n',
                encoding='utf-8'),
            'images': lambda package: (package / 'images.env').write_text(
                (package / 'images.env').read_text(encoding='utf-8') + '\n',
                encoding='utf-8'),
            'extra': lambda package: (package / 'extra.txt').write_text('extra', encoding='utf-8'),
            'checksums': lambda package: (package / 'SHA256SUMS').write_text(
                (package / 'SHA256SUMS').read_text(encoding='utf-8') + 'duplicate\n',
                encoding='utf-8'),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                package = self.copy_package()
                mutate(package)
                with self.assertRaises(ValueError):
                    release_pipeline.verify_package(VERSION, package)

    def test_downloaded_assets_are_verified_and_tampering_is_detected(self):
        with tempfile.TemporaryDirectory() as temporary:
            assets = Path(temporary) / 'assets'
            shutil.copytree(self.package, assets)
            checksums = release_pipeline.verify_downloaded_assets(self.package, assets)
            self.assertEqual(set(checksums), set(release_pipeline.PACKAGE_FILES) - {'SHA256SUMS'})
            (assets / 'release-manifest.json').write_text('tampered', encoding='utf-8')
            with self.assertRaises(ValueError):
                release_pipeline.verify_downloaded_assets(self.package, assets)
        with tempfile.TemporaryDirectory() as temporary:
            assets = Path(temporary) / 'assets'
            shutil.copytree(self.package, assets)
            (assets / 'extra.txt').write_text('extra', encoding='utf-8')
            with self.assertRaises(ValueError):
                release_pipeline.verify_downloaded_assets(self.package, assets)

    def test_release_notes_disclose_identity_and_risk(self):
        notes = (self.package / 'RELEASE_NOTES.md').read_text(encoding='utf-8')
        for value in (VERSION, TAG, self.manifest['source_commit'],
                      self.manifest['publication']['workflow_run_id'],
                      '**This is a stable artifact publication. It is not a production deployment.**',
                      'The attached `SHA256SUMS` covers every other attached asset.'):
            self.assertIn(value, notes)
        for row in self.manifest['images']:
            self.assertIn(row['service'], notes)
            self.assertIn(row['image'], notes)
            self.assertIn(row['digest'], notes)
        policy, _, _ = release_pipeline.load_risk_policy()
        for risk in policy['known_risks']:
            self.assertIn(risk['id'], notes)
            self.assertIn(risk['disclosure'], notes)


class ManifestSafety(unittest.TestCase):
    def setUp(self):
        self.path, self.manifest, _ = release_pipeline.load_stable(VERSION)

    def test_digest_validation_is_strict(self):
        valid = 'sha256:' + 'b' * 64
        self.assertEqual(release_pipeline.strict_digest(valid, 'digest'), valid)
        for value in ('b' * 64, 'sha256:' + 'B' * 64, 'sha256:' + 'b' * 63,
                      'sha256:' + 'b' * 65, 'sha256:' + '0' * 64,
                      'sha256:' + 'g' * 64, 'sha256:', None, 1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                release_pipeline.strict_digest(value, 'digest')

    def test_release_identity_and_attestations_fail_closed(self):
        changes = (
            ('tag', lambda item: item.__setitem__('tag', 'v0.1.1')),
            ('repository', lambda item: item.__setitem__('repository', 'other/repo')),
            ('sha', lambda item: item.__setitem__('source_commit', 'z' * 40)),
            ('attestation', lambda item: item['images'][0]['attestations'].__setitem__(
                'https://spdx.dev/Document', 'sha256:' + 'g' * 64)),
            ('signed', lambda item: item['images'][0].__setitem__('signed_attestation', True)),
            ('path', lambda item: item['publication'].__setitem__(
                'image_manifest_path', '../outside/image-manifest.json')),
        )
        for name, mutate in changes:
            with self.subTest(case=name):
                changed = deepcopy(self.manifest)
                mutate(changed)
                with self.assertRaises(ValueError):
                    release_pipeline.validate(changed, self.path)

    def test_images_env_must_match_authoritative_publication(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            manifest_path = parent / 'release-manifest.json'
            manifest_path.write_bytes(self.path.read_bytes())
            (parent / 'images.env').write_bytes(b'AUTH_IMAGE=wrong\n')
            with self.assertRaisesRegex(ValueError, 'images.env'):
                release_pipeline.validate(self.manifest, manifest_path)

    def test_image_digest_and_runtime_digest_drift_are_rejected(self):
        for field in ('digest', 'runtime_digest'):
            with self.subTest(field=field), self.assertRaises(ValueError):
                changed = deepcopy(self.manifest)
                changed['images'][0][field] = 'sha256:' + 'c' * 64
                release_pipeline.validate(changed, self.path)

    def test_qa_evidence_must_match_the_stable_source_and_verdict(self):
        changed = deepcopy(self.manifest)
        changed['qa_validation']['reference'] = 'release-manifests/v0.1.0-rc.2/qa-validation.json'
        with self.assertRaises(ValueError):
            release_pipeline.validate(changed, self.path)

    def test_publication_manifest_hash_and_source_cannot_change(self):
        changed = deepcopy(self.manifest)
        changed['publication']['image_manifest_sha256'] = 'd' * 64
        with self.assertRaises(ValueError):
            release_pipeline.validate(changed, self.path)
        changed = deepcopy(self.manifest)
        changed['source_commit'] = 'e' * 40
        with self.assertRaises(ValueError):
            release_pipeline.validate(changed, self.path)

    def test_stable_channel_rules_are_enforced(self):
        changed = deepcopy(self.manifest)
        changed['channel'] = 'rc'
        with self.assertRaises(ValueError):
            release_pipeline.validate(changed, self.path)

    def test_risk_policy_and_acceptance_rules(self):
        policy, policy_path, policy_sha = release_pipeline.load_risk_policy()
        self.assertEqual(policy_path, ROOT / 'infrastructure/registry/release-risk-policy.json')
        self.assertRegex(policy_sha, r'^[0-9a-f]{64}$')
        qa = json.loads((ROOT / self.manifest['qa_validation']['reference']).read_text(encoding='utf-8'))
        risk = release_pipeline.validate_risk_policy(policy, self.manifest, qa)
        self.assertFalse(risk['artifact_publication']['requires_risk_acceptance'])
        self.assertTrue(risk['production_deployment']['requires_risk_acceptance'])
        images = {row['service']: row['digest'] for row in self.manifest['images']}
        record = {
            'schema_version': 1,
            'version': VERSION,
            'tag': TAG,
            'source_commit': self.manifest['source_commit'],
            'scope': 'production_deployment',
            'status': 'accepted',
            'owner': 'Release Owner',
            'evidence': 'release-risk-acceptance-001',
            'accepted_at': '2026-11-01T00:00:00+00:00',
            'expires_at': '2027-11-01',
            'images': images,
            'risk_ids': ['silo_cve_2026_39414'],
        }
        release_pipeline.validate_risk_acceptance(
            record, VERSION, TAG, self.manifest['source_commit'], self.manifest['images'],
            'production_deployment', today=date(2026, 11, 28))
        expired = deepcopy(record)
        expired['expires_at'] = '2026-11-01'
        with self.assertRaises(ValueError):
            release_pipeline.validate_risk_acceptance(
                expired, VERSION, TAG, self.manifest['source_commit'], self.manifest['images'],
                'production_deployment', today=date(2026, 11, 28))
        future = deepcopy(record)
        future['accepted_at'] = '2027-01-01T00:00:00+00:00'
        with self.assertRaises(ValueError):
            release_pipeline.validate_risk_acceptance(
                future, VERSION, TAG, self.manifest['source_commit'], self.manifest['images'],
                'production_deployment', today=date(2026, 11, 28))
        wrong_images = deepcopy(record)
        wrong_images['images']['auth'] = 'sha256:' + 'f' * 64
        with self.assertRaises(ValueError):
            release_pipeline.validate_risk_acceptance(
                wrong_images, VERSION, TAG, self.manifest['source_commit'],
                self.manifest['images'], 'production_deployment', today=date(2026, 11, 28))

    def test_publication_request_requires_explicit_confirmation(self):
        self.assertEqual(release_pipeline.validate_request(VERSION)['dry_run'], True)
        with self.assertRaises(ValueError):
            release_pipeline.validate_request(VERSION, dry_run=False)
        self.assertTrue(release_pipeline.validate_request(
            VERSION, dry_run=False, confirm=VERSION)['confirmed'])
        with self.assertRaises(ValueError):
            release_pipeline.validate_request(VERSION, confirm='0.1.1')
        with self.assertRaises(ValueError):
            release_pipeline.validate_request('v' + VERSION)
        self.assertTrue(release_pipeline.validate_request(
            VERSION, dry_run=False, confirm=VERSION, require_publish=True)['confirmed'])


class TagSafety(unittest.TestCase):
    def test_ensure_tag_creates_annotated_tag_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, source, _, _ = make_repo(temporary)
            first = release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=True)
            self.assertEqual(first['status'], 'matching')
            self.assertEqual(first['local']['target'], source)
            self.assertEqual(first['local']['object'], first['remote']['object'])
            self.assertEqual(first['local']['identity']['Source-Commit'], source)
            second = release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=True)
            self.assertEqual(second['status'], 'matching')
            self.assertEqual(second['local']['object'], first['local']['object'])

    def test_ensure_tag_rejects_lightweight_tag(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, source, _, _ = make_repo(temporary)
            run_git(repo, 'tag', TAG, source)
            with self.assertRaises(ValueError):
                release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=False)

    def test_ensure_tag_rejects_wrong_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, source, other, _ = make_repo(temporary)
            run_git(repo, 'tag', '-a', TAG, '-m',
                    release_pipeline.tag_message(VERSION, source, SHA), other)
            with self.assertRaises(ValueError):
                release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=False)

    def test_ensure_tag_rejects_wrong_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, source, other, _ = make_repo(temporary)
            run_git(repo, 'tag', '-a', TAG, '-m',
                    release_pipeline.tag_message(VERSION, other, SHA), source)
            with self.assertRaises(ValueError):
                release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=False)

    def test_ensure_tag_refuses_remote_only_or_lightweight_tags(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, source, _, _ = make_repo(temporary)
            run_git(repo, 'tag', '-a', TAG, '-m',
                    release_pipeline.tag_message(VERSION, source, SHA), source)
            run_git(repo, 'push', 'origin', 'refs/tags/' + TAG)
            run_git(repo, 'tag', '-d', TAG)
            with self.assertRaises(ValueError):
                release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=True)
        with tempfile.TemporaryDirectory() as temporary:
            repo, source, _, _ = make_repo(temporary)
            run_git(repo, 'tag', TAG, source)
            run_git(repo, 'push', 'origin', 'refs/tags/' + TAG)
            run_git(repo, 'tag', '-d', TAG)
            with self.assertRaises(ValueError):
                release_pipeline.ensure_tag(repo, VERSION, source, SHA, verify_remote=True)


class ReleaseReconciliation(unittest.TestCase):
    expected = {'a': {'size': 3, 'sha256': 'a' * 64},
                'b': {'size': 5, 'sha256': 'b' * 64}}

    def test_absent_and_draft_reconciliation(self):
        self.assertEqual(release_pipeline.reconcile_release(None, TAG, self.expected),
                         {'status': 'absent', 'upload': ['a', 'b'], 'publish': True})
        draft = {'tagName': TAG, 'isDraft': True, 'isPrerelease': False,
                 'assets': [{'name': 'a', 'size': 3}]}
        self.assertEqual(release_pipeline.reconcile_release(draft, TAG, self.expected),
                         {'status': 'draft', 'upload': ['b'], 'publish': True})

    def test_published_complete_release_is_accepted(self):
        published = {'tagName': TAG, 'isDraft': False, 'isPrerelease': False,
                     'assets': [{'name': 'a', 'size': 3}, {'name': 'b', 'size': 5}]}
        self.assertEqual(release_pipeline.reconcile_release(published, TAG, self.expected),
                         {'status': 'published', 'upload': [], 'publish': False})

    def test_unsafe_release_states_are_rejected(self):
        base = {'tagName': TAG, 'isDraft': True, 'isPrerelease': False,
                'assets': [{'name': 'a', 'size': 3}, {'name': 'b', 'size': 5}]}
        cases = {
            'wrong-tag': dict(base, tagName='v0.1.1'),
            'prerelease': dict(base, isPrerelease=True),
            'missing': dict(base, isDraft=False, assets=[{'name': 'a', 'size': 3}]),
            'unexpected': dict(base, assets=base['assets'] + [{'name': 'c', 'size': 1}]),
            'duplicate': dict(base, assets=base['assets'] + [{'name': 'a', 'size': 3}]),
            'size': dict(base, assets=[{'name': 'a', 'size': 4}, {'name': 'b', 'size': 5}]),
            'inventory': dict(base, assets=None),
        }
        for name, release in cases.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                release_pipeline.reconcile_release(release, TAG, self.expected)

    def test_release_body_must_match_notes(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            (package / 'RELEASE_NOTES.md').write_text('notes\n', encoding='utf-8')
            release_pipeline.verify_release_body({'body': 'notes\r\n'}, package)
            with self.assertRaises(ValueError):
                release_pipeline.verify_release_body({'body': 'different'}, package)
            with self.assertRaises(ValueError):
                release_pipeline.verify_release_body({}, package)


class PublishedVerification(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._temporary.cleanup)
        cls.package = Path(cls._temporary.name) / 'package'
        cls.manifest_path, cls.manifest, _ = release_pipeline.load_stable(VERSION)
        cls.plan = release_pipeline.build_release_plan(VERSION)
        release_pipeline.build_package(VERSION, cls.package)

    def release_json(self, package, **overrides):
        assets = [{'name': name, 'size': (package / name).stat().st_size}
                  for name in release_pipeline.PACKAGE_FILES]
        release = {
            'tagName': TAG,
            'isDraft': False,
            'isPrerelease': False,
            'body': (package / 'RELEASE_NOTES.md').read_text(encoding='utf-8'),
            'assets': assets,
            'url': 'https://github.com/example/releases/tag/' + TAG,
        }
        release.update(overrides)
        path = Path(tempfile.mkdtemp()) / 'release.json'
        self.addCleanup(shutil.rmtree, path.parent, True)
        path.write_text(json.dumps(release), encoding='utf-8')
        return path

    def verify(self, package, release_path, assets):
        tag = {'object_type': 'tag', 'target': self.manifest['source_commit'],
               'object': 'a' * 40, 'identity': {}}
        with mock.patch.object(release_pipeline, 'verify_tag_object', return_value=tag):
            return release_pipeline.verify_published(VERSION, package, assets, release_path)

    def test_verify_published_accepts_complete_release(self):
        with tempfile.TemporaryDirectory() as temporary:
            assets = Path(temporary) / 'assets'
            shutil.copytree(self.package, assets)
            result = self.verify(self.package, self.release_json(self.package), assets)
            self.assertEqual(result['status'], 'verified')
            self.assertEqual(result['release']['source_commit'], self.manifest['source_commit'])
            self.assertEqual(len(result['images']), 9)
            self.assertTrue(result['not_a_deployment'])

    def test_verify_published_rejects_unsafe_or_tampered_states(self):
        cases = {
            'draft': {'isDraft': True},
            'prerelease': {'isPrerelease': True},
            'body': {'body': 'different'},
            'missing': {'assets': [{'name': 'release-manifest.json', 'size': 1}]},
        }
        for name, overrides in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temporary:
                assets = Path(temporary) / 'assets'
                shutil.copytree(self.package, assets)
                release_path = self.release_json(self.package, **overrides)
                with self.assertRaises(ValueError):
                    self.verify(self.package, release_path, assets)
        with tempfile.TemporaryDirectory() as temporary:
            assets = Path(temporary) / 'assets'
            shutil.copytree(self.package, assets)
            (assets / 'release-manifest.json').write_text('tampered', encoding='utf-8')
            with self.assertRaises(ValueError):
                self.verify(self.package, self.release_json(self.package), assets)

    def test_remote_tag_must_match_for_post_publication_audit(self):
        with tempfile.TemporaryDirectory() as temporary:
            assets = Path(temporary) / 'assets'
            shutil.copytree(self.package, assets)
            release_path = self.release_json(self.package)
            with mock.patch.object(release_pipeline, 'tag_state', return_value={
                    'status': 'local-only', 'local': {'target': self.manifest['source_commit']},
                    'remote': None}):
                with self.assertRaisesRegex(ValueError, 'remote tag'):
                    release_pipeline.verify_published(VERSION, self.package, assets,
                                                      release_path, verify_remote=True)


class EnvironmentAndWorkflow(unittest.TestCase):
    def test_execute_requires_protected_workflow_job(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
                ValueError, 'GITHUB_ACTIONS'):
            release_pipeline.require_publication_context(release_pipeline.REPOSITORY)
        expected = {
            'GITHUB_ACTIONS': 'true',
            'GITHUB_REPOSITORY': release_pipeline.REPOSITORY,
            'GITHUB_REF': 'refs/heads/main',
            'GITHUB_REF_PROTECTED': 'true',
            'GITHUB_WORKFLOW': 'Stable release',
            'GITHUB_JOB': 'publish',
            'GITHUB_RUN_ID': '123',
            'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_SHA': 'a' * 40,
            'GITHUB_ACTOR': 'kavindacena99',
        }
        with mock.patch.dict(os.environ, expected, clear=True), mock.patch.object(
                release_pipeline, 'fetch_environment', return_value={'required_reviewers': 1}) as check, \
                mock.patch.object(release_pipeline, 'fetch_run_approval',
                                  return_value={'state': 'approved'}) as approval:
            self.assertEqual(release_pipeline.require_publication_context(
                release_pipeline.REPOSITORY), {
                    'environment': {'required_reviewers': 1},
                    'approval': {'state': 'approved'}})
            check.assert_called_once()
            approval.assert_called_once()
        changed = dict(expected, GITHUB_REF_PROTECTED='false')
        with mock.patch.dict(os.environ, changed, clear=True), self.assertRaisesRegex(
                ValueError, 'GITHUB_REF_PROTECTED'):
            release_pipeline.require_publication_context(release_pipeline.REPOSITORY)
        changed = dict(expected, GITHUB_RUN_ATTEMPT='2')
        with mock.patch.dict(os.environ, changed, clear=True), self.assertRaisesRegex(
                ValueError, 'fresh workflow run'):
            release_pipeline.require_publication_context(release_pipeline.REPOSITORY)

    def test_environment_requires_reviewers_and_valid_metadata(self):
        payload = {
            'name': 'stable-release',
            'can_admins_bypass': True,
            'deployment_branch_policy': {'protected_branches': True,
                                         'custom_branch_policies': False},
            'protection_rules': [{
                'type': 'required_reviewers',
                'prevent_self_review': False,
                'reviewers': [{'type': 'User', 'reviewer': {'login': 'kavindacena99'}}],
            }],
        }
        result = release_pipeline.validate_environment(payload)
        self.assertEqual(result['required_reviewers'], 1)
        self.assertFalse(result['prevent_self_review'])
        self.assertTrue(result['can_admins_bypass'])
        for changed in (
                dict(payload, name='other'),
                dict(payload, deployment_branch_policy=None),
                dict(payload, protection_rules=[{
                    'type': 'required_reviewers', 'prevent_self_review': True,
                    'reviewers': [{'type': 'User', 'reviewer': {'login': 'kavindacena99'}}]}]),
                dict(payload, protection_rules=[{
                    'type': 'required_reviewers', 'prevent_self_review': False,
                    'reviewers': [{'type': 'User', 'reviewer': {'login': 'someone-else'}}]}]),
                dict(payload, protection_rules=[]),
                dict(payload, protection_rules=[{'type': 'required_reviewers', 'reviewers': []}]),
                dict(payload, protection_rules=[{'type': 'required_reviewers',
                                                 'reviewers': [{'type': 'User'}]}]),
                dict(payload, protection_rules=[None]),
                dict(payload, protection_rules=[{'type': 'required_reviewers',
                                                 'reviewers': [None]}])):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                release_pipeline.validate_environment(changed)

    def test_actual_run_approval_is_required(self):
        run = {'id': 123, 'event': 'workflow_dispatch', 'head_branch': 'main',
               'head_sha': 'a' * 40, 'run_attempt': 1,
               'actor': {'login': 'kavindacena99'}}
        review = {'state': 'approved', 'user': {'login': 'kavindacena99'},
                  'environments': [{'name': 'stable-release'}]}
        self.assertEqual(release_pipeline.validate_run_approval(
            run, [review], '123', 'a' * 40, 'kavindacena99')['state'], 'approved')
        for name, changed_run, reviews in (
                ('no approval', run, []),
                ('wrong environment', run, [dict(review, environments=[{'name': 'qa'}])]),
                ('wrong reviewer', run, [dict(review, user={'login': 'other'})]),
                ('rejected', run, [dict(review, state='rejected')]),
                ('wrong source', dict(run, head_sha='b' * 40), [review]),
                ('rerun', dict(run, run_attempt=2), [review]),
                ('wrong event', dict(run, event='pull_request'), [review])):
            with self.subTest(case=name), self.assertRaises(ValueError):
                release_pipeline.validate_run_approval(
                    changed_run, reviews, '123', 'a' * 40, 'kavindacena99')

    def test_fetch_environment_requires_a_token(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(ValueError):
            release_pipeline.fetch_environment('kavindacena99/University-Course-Management-System')

    def test_workflow_is_guarded_and_dry_run_by_default(self):
        workflow_path = ROOT / '.github/workflows/release-stable.yml'
        text = workflow_path.read_text(encoding='utf-8')
        data = yaml.safe_load(text)
        triggers = data.get('on', data.get(True))
        self.assertEqual(set(triggers), {'workflow_dispatch'})
        self.assertEqual(data['permissions'], {'contents': 'read'})
        self.assertEqual(set(data['jobs']), {'guard', 'validate', 'publish'})
        publish = data['jobs']['publish']
        self.assertEqual(publish['needs'], 'validate')
        self.assertEqual(publish['environment']['name'], 'stable-release')
        self.assertEqual(publish['permissions'], {'contents': 'write', 'actions': 'read'})
        condition = publish['if']
        self.assertIn('!inputs.dry_run', condition)
        self.assertIn('inputs.confirm_publish == inputs.version', condition)
        self.assertIn('github.ref_protected', condition)
        self.assertEqual(triggers['workflow_dispatch']['inputs']['dry_run']['default'], True)
        self.assertEqual(triggers['workflow_dispatch']['inputs']['confirm_publish']['default'], '')
        for command in ('stable-plan', 'package', 'verify-package'):
            self.assertIn(command, text)
        for command in ('environment-check', 'publish', 'verify-published'):
            self.assertIn(command, text)
        self.assertIn('--verify-remote', text)
        for forbidden in ('--force', 'gh release delete', 'docker build', 'docker push',
                          'kubectl', 'helm', 'prepare-deployment.yml'):
            self.assertNotIn(forbidden, text)


if __name__ == '__main__':
    unittest.main()
