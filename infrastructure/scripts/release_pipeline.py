"""Create, validate, package and publish immutable semantic release records."""
import argparse
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
import registry_pipeline

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / 'infrastructure/registry/release-manifest.schema.json'
RISK_POLICY_SCHEMA = ROOT / 'infrastructure/registry/release-risk-policy.schema.json'
RISK_POLICY = ROOT / 'infrastructure/registry/release-risk-policy.json'
RC = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)-rc\.([1-9]\d*)$')
STABLE = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')
SHA = re.compile(r'[0-9a-f]{40}\Z')
HEX = frozenset('0123456789abcdef')
REPOSITORY = 'kavindacena99/University-Course-Management-System'
DEFAULT_BRANCH = 'main'
RELEASE_ENVIRONMENT = 'stable-release'
PACKAGE_FILES = ('RELEASE_NOTES.md', 'SHA256SUMS', 'image-manifest.json', 'images.env',
                 'qa-validation.json', 'release-evidence.json', 'release-manifest.json')
COPY_ASSETS = ('release-manifest.json', 'images.env', 'qa-validation.json', 'image-manifest.json')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    Path(path).write_bytes((json.dumps(value, indent=2, sort_keys=True) + '\n').encode('utf-8'))


def sha256_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def sha256_file(path):
    return sha256_bytes(Path(path).read_bytes())


def strict_digest(value, field):
    """Validate a real sha256 digest, including every payload character."""
    if not isinstance(value, str):
        raise ValueError(field + ': digest must be a string')
    if len(value) != 71 or not value.startswith('sha256:'):
        raise ValueError(field + ': expected sha256: followed by exactly 64 lowercase hex characters')
    payload = value[7:]
    invalid = [(character, ord(character)) for character in payload if character not in HEX]
    if invalid:
        character, code = invalid[0]
        raise ValueError(field + ': non-hex character ' + repr(character) + ' (U+' + format(code, '04X') + ')')
    if payload == '0' * 64:
        raise ValueError(field + ': placeholder digest is not accepted')
    return value


def strict_sha(value, field):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError(field + ': expected a full lowercase 40-character Git SHA')
    return value


def _relative_inside(path, parent, field):
    raw = path if isinstance(path, str) else str(path)
    path = Path(path)
    if path.is_absolute() or '..' in path.parts or '\\' in raw:
        raise ValueError(field + ': expected a normalized relative repository path')
    resolved = (ROOT / path).resolve()
    if not resolved.is_relative_to(Path(parent).resolve()):
        raise ValueError(field + ': path escapes ' + str(parent))
    if (ROOT / path).is_symlink():
        raise ValueError(field + ': symbolic links are not accepted')
    return ROOT / path


def validate_images(images, expected):
    if not isinstance(images, list) or len(images) != 9:
        raise ValueError('Release must contain exactly nine image records')
    if not isinstance(expected, list) or len(expected) != 9:
        raise ValueError('Authoritative publication must contain exactly nine image records')
    expected_by_service = {row.get('service'): row for row in expected}
    if len(expected_by_service) != 9:
        raise ValueError('Authoritative publication contains duplicate services')
    if [row.get('service') for row in images] != [row.get('service') for row in expected]:
        raise ValueError('Release image order differs from the authoritative publication')
    for index, row in enumerate(images):
        if not isinstance(row, dict):
            raise ValueError(f'images[{index}]: image record must be an object')
        service = row.get('service')
        if service not in expected_by_service:
            raise ValueError(f'images[{index}]: unknown service {service!r}')
        field = f'images[{index}] ({service})'
        strict_digest(row.get('digest'), field + '.digest')
        strict_digest(row.get('runtime_digest'), field + '.runtime_digest')
        attestations = row.get('attestations')
        if not isinstance(attestations, dict) or len(attestations) < 2:
            raise ValueError(field + '.attestations: SPDX and SLSA statements are required')
        for reference, value in attestations.items():
            if not isinstance(reference, str) or not reference:
                raise ValueError(field + '.attestations: invalid predicate reference')
            strict_digest(value, field + '.attestations[' + reference + ']')
        if row.get('signed_attestation') is not False:
            raise ValueError(field + '.signed_attestation: must remain false; signed provenance is not claimed')
        if row.get('sbom_reference') != row.get('image') + '@' + row.get('digest'):
            raise ValueError(field + '.sbom_reference: must reference the verified image digest')
        if row.get('provenance_reference') != row.get('image') + '@' + row.get('digest'):
            raise ValueError(field + '.provenance_reference: must reference the verified image digest')
        if row.get('platforms') != ['linux/amd64']:
            raise ValueError(field + '.platforms: expected linux/amd64')
        for key in ('build_status', 'scan_status', 'registry_scan_status', 'pull_status'):
            if row.get(key) != ('success' if key == 'build_status' else 'passed'):
                raise ValueError(field + '.' + key + ': verification did not pass')
        if row != expected_by_service[service]:
            differing = sorted(key for key in set(row) | set(expected_by_service[service])
                               if row.get(key) != expected_by_service[service].get(key))
            raise ValueError(field + ': differs from authoritative publication in ' + ', '.join(differing))


def validate_publication(manifest):
    publication = manifest.get('publication')
    if not isinstance(publication, dict):
        raise ValueError('Publication metadata is missing')
    raw_path = publication.get('image_manifest_path')
    if not isinstance(raw_path, str):
        raise ValueError('Publication manifest path is missing')
    publication_path = _relative_inside(raw_path, ROOT / 'release-manifests/phase-4',
                                        'publication.image_manifest_path')
    if publication_path.parent.name != manifest['source_commit'] or publication_path.name != 'image-manifest.json':
        raise ValueError('Publication manifest path does not match the source commit')
    if not publication_path.is_file():
        raise ValueError('Original Phase 4 publication manifest is missing')
    raw = publication_path.read_bytes()
    if sha256_bytes(raw) != publication.get('image_manifest_sha256'):
        raise ValueError('Publication manifest SHA-256 differs from the stable manifest')
    try:
        source = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError('Publication manifest is not valid JSON: ' + str(error)) from error
    registry_pipeline.validate_manifest(source)
    if source.get('publication_complete') is not True or source.get('registry_access_verified') is not True:
        raise ValueError('Publication is not complete and registry-verified')
    if manifest['repository'] != source['source']['repository']:
        raise ValueError('Repository differs from the authoritative publication')
    if manifest['source_commit'] != source['source']['commit']:
        raise ValueError('Source commit differs from the authoritative publication')
    if source['source']['ref'] != 'refs/heads/' + manifest['source_branch']:
        raise ValueError('Source branch differs from the authoritative publication')
    if manifest['publication'].get('workflow_run_id') != source['workflow']['run_id']:
        raise ValueError('Publication workflow run differs from the authoritative publication')
    if manifest['publication'].get('workflow_url') != source['workflow']['url']:
        raise ValueError('Publication workflow URL differs from the authoritative publication')
    if manifest['publication'].get('published_at') != source['published_at']:
        raise ValueError('Publication timestamp differs from the authoritative publication')
    validate_images(manifest.get('images'), source.get('images'))
    return source


def validate_qa(manifest):
    qa_validation = manifest.get('qa_validation')
    if not isinstance(qa_validation, dict) or qa_validation.get('status') != 'passed':
        raise ValueError('Stable release requires a passed QA verdict')
    reference = qa_validation.get('reference')
    if not isinstance(reference, str) or not reference:
        raise ValueError('Passed QA requires a retained evidence reference')
    qa_path = _relative_inside(reference, ROOT / 'release-manifests', 'qa_validation.reference')
    if not qa_path.is_file():
        raise ValueError('QA evidence file is missing')
    qa = read(qa_path)
    if qa.get('schema_version') != 1:
        raise ValueError('QA evidence schema is unsupported')
    version = qa.get('version')
    if not isinstance(version, str) or not RC.fullmatch(version) or qa.get('tag') != 'v' + version:
        raise ValueError('QA evidence does not identify an RC version and tag')
    if qa_path.parent.name != 'v' + version:
        raise ValueError('QA evidence is not inside its expected release-manifest directory')
    rc_manifest_path = qa_path.parent / 'release-manifest.json'
    if not rc_manifest_path.is_file():
        raise ValueError('QA evidence directory has no RC release manifest')
    rc_manifest = read(rc_manifest_path)
    if rc_manifest.get('version') != version or rc_manifest.get('tag') != qa.get('tag'):
        raise ValueError('QA evidence version differs from its RC release manifest')
    if rc_manifest.get('source_commit') != manifest['source_commit']:
        raise ValueError('QA evidence RC manifest source differs from the stable source')
    if qa.get('verdict') != 'passed':
        raise ValueError('QA verdict must be exactly passed')
    if qa.get('source_commit') != manifest['source_commit']:
        raise ValueError('QA source commit differs from the stable source commit')
    qa_images = qa.get('images')
    if not isinstance(qa_images, dict):
        raise ValueError('QA image digests are missing')
    stable_images = {row['service']: row['digest'] for row in manifest['images']}
    if set(qa_images) != set(stable_images):
        raise ValueError('QA image services differ from the stable image inventory')
    for service, value in qa_images.items():
        strict_digest(value, 'qa.images[' + service + ']')
    if qa_images != stable_images:
        raise ValueError('QA image digests differ from the stable image digests')
    if qa.get('publication_workflow_run_id') != manifest['publication']['workflow_run_id']:
        raise ValueError('QA publication workflow differs from the stable publication')
    release_hash = qa.get('release_manifest_sha256')
    if not isinstance(release_hash, str) or not re.fullmatch(r'[0-9a-f]{64}', release_hash):
        raise ValueError('QA release manifest SHA-256 is missing or malformed')
    raw_manifest = rc_manifest_path.read_bytes()
    normalized = raw_manifest.replace(b'\r\n', b'\n')
    # QA evidence was recorded on Windows and may hash a CRLF-normalized manifest.
    accepted_hashes = {sha256_bytes(raw_manifest), sha256_bytes(normalized),
                       sha256_bytes(normalized.replace(b'\n', b'\r\n'))}
    if release_hash not in accepted_hashes:
        raise ValueError('QA release manifest SHA-256 differs from the RC release manifest')
    if qa.get('environment') != 'qa':
        raise ValueError('Stable promotion requires the recorded isolated QA environment')
    if qa.get('promotion_eligible') is not True:
        raise ValueError('QA evidence does not declare promotion eligibility')
    if not isinstance(qa.get('prodlike_deployed'), bool):
        raise ValueError('QA evidence must record whether PROD-like deployment occurred')
    limitations = qa.get('limitations')
    if not isinstance(limitations, list) or not limitations or any(
            not isinstance(item, str) or not item.strip() for item in limitations):
        raise ValueError('QA evidence must disclose its known limitations')
    checks = qa.get('checks')
    if not isinstance(checks, dict) or not checks:
        raise ValueError('QA evidence must record its acceptance checks')
    browser = qa.get('browser')
    if not isinstance(browser, dict):
        raise ValueError('QA browser acceptance summary is missing')
    for key in ('passed', 'failed', 'skipped'):
        if not isinstance(browser.get(key), int) or browser[key] < 0:
            raise ValueError('QA browser summary field is invalid: ' + key)
    if browser['failed'] != 0 or browser['skipped'] != 0:
        raise ValueError('QA browser acceptance must have zero failures and zero skips')
    if not isinstance(browser.get('scenarios'), list) or not browser['scenarios']:
        raise ValueError('QA browser acceptance scenarios are missing')
    return qa


def validate_images_env(manifest_path, source):
    env_path = Path(manifest_path).parent / 'images.env'
    if env_path.is_symlink() or not env_path.is_file():
        raise ValueError('Release images.env is missing or is a symbolic link')
    actual = env_path.read_bytes().replace(b'\r\n', b'\n')
    expected = ''.join(row['service'].upper().replace('-', '_') + '_IMAGE=' + row['image'] + '@' +
                       row['digest'] + '\n' for row in source['images']).encode('utf-8')
    if actual != expected:
        raise ValueError('Release images.env differs from the authoritative publication')


def validate(manifest, path=None):
    schema = read(SCHEMA)
    Draft202012Validator.check_schema(schema)
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(manifest)
    except ValidationError as error:
        raise ValueError('Release manifest fails JSON Schema: ' + error.message) from error
    channel = manifest.get('channel')
    match = RC.fullmatch(manifest['version']) if channel == 'rc' else STABLE.fullmatch(manifest['version'])
    if not match or manifest.get('tag') != 'v' + manifest['version']:
        raise ValueError('Version, tag and channel mismatch')
    if channel == 'rc':
        if manifest.get('rc_number') != int(match.group(4)):
            raise ValueError('RC number mismatch')
    elif channel == 'stable':
        if manifest.get('rc_number') is not None:
            raise ValueError('Stable release must not carry an RC number')
        if manifest.get('qa_validation', {}).get('status') != 'passed':
            raise ValueError('Stable release requires passed QA')
    else:
        raise ValueError('Unsupported release channel')
    if manifest.get('repository') != REPOSITORY:
        raise ValueError('Unexpected repository identity')
    if manifest.get('source_branch') != DEFAULT_BRANCH:
        raise ValueError('Release source branch must be ' + DEFAULT_BRANCH)
    strict_sha(manifest.get('source_commit'), 'source_commit')
    qa_validation = manifest.get('qa_validation', {})
    if channel == 'rc' and qa_validation.get('status') == 'pending' and qa_validation.get('reference') is not None:
        raise ValueError('Pending QA must not carry an evidence reference')
    source = validate_publication(manifest)
    if channel == 'stable':
        validate_qa(manifest)
    if path:
        validate_images_env(path, source)
    return source


def load_stable(version):
    if not isinstance(version, str) or not STABLE.fullmatch(version):
        raise ValueError('Expected a stable MAJOR.MINOR.PATCH version')
    path = ROOT / 'release-manifests' / ('v' + version) / 'release-manifest.json'
    if not path.is_file():
        raise ValueError('Stable release manifest is missing: ' + str(path))
    manifest = read(path)
    source = validate(manifest, path)
    if manifest['version'] != version:
        raise ValueError('Stable manifest version differs from the requested version')
    return path, manifest, source


def create_rc(version, publication, manifest_artifact_url, evidence_artifact_url):
    match = RC.fullmatch(version)
    if not match:
        raise ValueError('Expected MAJOR.MINOR.PATCH-rc.N')
    source = read(publication)
    registry_pipeline.validate_manifest(source)
    directory = ROOT / 'release-manifests' / ('v' + version)
    if directory.exists():
        raise FileExistsError('Release directory already exists; RC overwrite refused')
    relative = Path(publication).resolve().relative_to(ROOT)
    manifest = {
        'schema_version': 1, 'version': version, 'tag': 'v' + version,
        'channel': 'rc', 'rc_number': int(match.group(4)),
        'repository': source['source']['repository'],
        'source_commit': source['source']['commit'], 'source_branch': 'main',
        'publication': {
            'workflow_run_id': source['workflow']['run_id'],
            'workflow_url': source['workflow']['url'],
            'image_manifest_path': relative.as_posix(),
            'image_manifest_sha256': sha256_file(publication),
            'manifest_artifact_url': manifest_artifact_url,
            'evidence_artifact_url': evidence_artifact_url,
            'published_at': source['published_at'],
        },
        'images': source['images'],
        'qa_validation': {'status': 'pending', 'reference': None},
        'created_at': datetime.now(timezone.utc).isoformat(),
    }
    validate(manifest)
    directory.mkdir(parents=True)
    (directory / 'release-manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    shutil.copyfile(Path(publication).parent / 'images.env', directory / 'images.env')
    validate(manifest, directory / 'release-manifest.json')
    print(directory)


def run_command(args, *, cwd=ROOT, input=None, check=False, env=None):
    result = subprocess.run([str(value) for value in args], cwd=str(cwd), input=input,
                            capture_output=True, text=True, encoding='utf-8', errors='replace', env=env)
    if check and result.returncode:
        details = (result.stderr or result.stdout).strip()
        raise RuntimeError(Path(str(args[0])).name + ' failed (exit ' + str(result.returncode) + '): ' + details)
    return result


def _git(repo_root, *args, check=True, command=run_command):
    return command(['git', *args], cwd=repo_root, check=check)


def git_ref_exists(repo_root, ref, command=run_command):
    return _git(repo_root, 'show-ref', '--verify', '--quiet', ref, check=False, command=command).returncode == 0


def git_object_type(repo_root, ref, command=run_command):
    result = _git(repo_root, 'cat-file', '-t', ref, check=False, command=command)
    return result.stdout.strip() if result.returncode == 0 else None


def verify_source_commit(repo_root, source_commit, branch=DEFAULT_BRANCH, remote='origin',
                         verify_remote=False, command=run_command):
    strict_sha(source_commit, 'source_commit')
    if git_object_type(repo_root, source_commit + '^{commit}', command=command) != 'commit':
        raise ValueError('Source commit does not exist locally')
    if verify_remote:
        _git(repo_root, 'fetch', '--no-tags', remote,
             'refs/heads/' + branch + ':refs/remotes/' + remote + '/' + branch,
             check=True, command=command)
    candidates = ['refs/remotes/' + remote + '/' + branch, 'refs/heads/' + branch]
    branch_ref = next((ref for ref in candidates if git_ref_exists(repo_root, ref, command=command)), None)
    if branch_ref is None:
        raise ValueError('Intended source branch is unavailable: ' + branch)
    result = _git(repo_root, 'merge-base', '--is-ancestor', source_commit, branch_ref,
                  check=False, command=command)
    if result.returncode:
        raise ValueError('Source commit is not reachable from ' + branch_ref)
    return branch_ref


def tag_message(version, source_commit, manifest_sha256, repository=REPOSITORY):
    return '\n'.join([
        'UCM stable release v' + version,
        '',
        'Repository: ' + repository,
        'Release: v' + version,
        'Channel: stable',
        'Source-Commit: ' + source_commit,
        'Release-Manifest-SHA256: ' + manifest_sha256,
        'Artifact-Publication: GitHub Release assets only; not a production deployment.',
        '',
    ])


def parse_tag_identity(message):
    identity = {}
    for line in message.splitlines():
        if ': ' in line:
            key, value = line.split(': ', 1)
            identity[key] = value
    return identity


def verify_tag_object(repo_root, tag, source_commit, manifest_sha256, repository=REPOSITORY,
                      command=run_command):
    ref = 'refs/tags/' + tag
    if not git_ref_exists(repo_root, ref, command=command):
        return None
    object_type = git_object_type(repo_root, ref, command=command)
    if object_type != 'tag':
        raise ValueError('Existing ' + tag + ' is not an annotated tag')
    peeled = _git(repo_root, 'rev-parse', ref + '^{commit}', command=command).stdout.strip()
    if peeled != source_commit:
        raise ValueError('Existing ' + tag + ' targets ' + peeled + ', expected ' + source_commit)
    message = _git(repo_root, 'for-each-ref', '--format=%(contents)', ref, command=command).stdout
    identity = parse_tag_identity(message)
    expected = {
        'Repository': repository,
        'Release': tag,
        'Channel': 'stable',
        'Source-Commit': source_commit,
        'Release-Manifest-SHA256': manifest_sha256,
    }
    for key, value in expected.items():
        if identity.get(key) != value:
            raise ValueError('Existing ' + tag + ' tag identity differs at ' + key)
    return {'object_type': object_type, 'target': peeled, 'object': _git(
        repo_root, 'rev-parse', ref, command=command).stdout.strip(), 'identity': identity}


def remote_tag_state(repo_root, tag, remote='origin', command=run_command):
    result = _git(repo_root, 'ls-remote', '--tags', remote, 'refs/tags/' + tag,
                  'refs/tags/' + tag + '^{}', check=False, command=command)
    if result.returncode:
        raise RuntimeError('Unable to read remote tags from ' + remote + ': ' + (result.stderr or result.stdout).strip())
    state = {}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        object_id, ref = line.split('\t', 1)
        if ref == 'refs/tags/' + tag:
            state['object'] = object_id
        elif ref == 'refs/tags/' + tag + '^{}':
            state['peeled'] = object_id
    if not state:
        return None
    if 'peeled' not in state:
        raise ValueError('Remote ' + tag + ' is not an annotated tag')
    return state


def tag_state(repo_root, version, source_commit, manifest_sha256, remote='origin',
              verify_remote=False, command=run_command):
    tag = 'v' + version
    local = verify_tag_object(repo_root, tag, source_commit, manifest_sha256, command=command)
    remote_value = remote_tag_state(repo_root, tag, remote, command=command) if verify_remote else None
    if remote_value:
        if remote_value['peeled'] != source_commit:
            raise ValueError('Remote ' + tag + ' targets ' + remote_value['peeled'] +
                             ', expected ' + source_commit)
        if local is None:
            raise ValueError('Remote ' + tag + ' exists but its local tag object is unavailable; fetch tags')
        if remote_value.get('object') != local['object']:
            raise ValueError('Remote ' + tag + ' object differs from the verified local tag')
    if local and remote_value:
        status = 'matching'
    elif local:
        status = 'local-only'
    elif remote_value:
        status = 'remote-only'
    else:
        status = 'absent'
    return {'tag': tag, 'status': status, 'local': local, 'remote': remote_value}


def ensure_tag(repo_root, version, source_commit, manifest_sha256, remote='origin',
               verify_remote=True, command=run_command):
    tag = 'v' + version
    state = tag_state(repo_root, version, source_commit, manifest_sha256, remote,
                      verify_remote=verify_remote, command=command)
    if state['status'] == 'absent':
        result = _git(repo_root, 'tag', '-a', tag, '-m',
                      tag_message(version, source_commit, manifest_sha256), source_commit,
                      check=False, command=command)
        if result.returncode:
            state = tag_state(repo_root, version, source_commit, manifest_sha256, remote,
                              verify_remote=verify_remote, command=command)
            if state['status'] == 'absent':
                raise RuntimeError('Unable to create annotated tag ' + tag + ': ' +
                                   (result.stderr or result.stdout).strip())
        else:
            state = tag_state(repo_root, version, source_commit, manifest_sha256, remote,
                              verify_remote=verify_remote, command=command)
    if verify_remote and state['status'] == 'local-only':
        result = _git(repo_root, 'push', remote, 'refs/tags/' + tag, check=False, command=command)
        if result.returncode:
            remote_value = remote_tag_state(repo_root, tag, remote, command=command)
            if not remote_value or remote_value['peeled'] != source_commit:
                raise RuntimeError('Unable to push tag ' + tag + ' without force: ' +
                                   (result.stderr or result.stdout).strip())
        state = tag_state(repo_root, version, source_commit, manifest_sha256, remote,
                          verify_remote=True, command=command)
    if state['status'] not in ('matching', 'local-only'):
        raise RuntimeError('Tag ' + tag + ' is not in a safe state: ' + state['status'])
    return state


def validate_request(version, dry_run=True, confirm='', require_publish=False):
    if not isinstance(version, str) or not STABLE.fullmatch(version):
        raise ValueError('Expected a stable MAJOR.MINOR.PATCH version')
    if confirm and confirm != version:
        raise ValueError('Confirmation does not match the requested version')
    if not dry_run or require_publish:
        if confirm != version:
            raise ValueError('Publication requires explicit confirmation matching the version')
    return {'version': version, 'dry_run': dry_run, 'confirmed': confirm == version}


def require_publication_context(repository, environment=RELEASE_ENVIRONMENT):
    """Reject direct publication outside the approved GitHub Environment job."""
    if environment != RELEASE_ENVIRONMENT:
        raise ValueError('Stable publication requires the ' + RELEASE_ENVIRONMENT + ' environment')
    expected = {
        'GITHUB_ACTIONS': 'true',
        'GITHUB_REPOSITORY': repository,
        'GITHUB_REF': 'refs/heads/' + DEFAULT_BRANCH,
        'GITHUB_REF_PROTECTED': 'true',
        'GITHUB_WORKFLOW': 'Stable release',
        'GITHUB_JOB': 'publish',
    }
    for name, value in expected.items():
        if os.environ.get(name) != value:
            raise ValueError('Stable publication requires the protected GitHub Actions '
                             'environment job; invalid ' + name)
    run_id = os.environ.get('GITHUB_RUN_ID', '')
    if not re.fullmatch(r'[1-9][0-9]*', run_id):
        raise ValueError('Stable publication requires a valid GitHub Actions run ID')
    if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        raise ValueError('Stable publication requires a fresh workflow run; start a new run instead of rerunning a job')
    head_sha = strict_sha(os.environ.get('GITHUB_SHA'), 'GITHUB_SHA')
    actor = os.environ.get('GITHUB_ACTOR', '')
    if not actor:
        raise ValueError('Stable publication requires a GitHub Actions actor')
    policy = fetch_environment(repository, environment)
    approval = fetch_run_approval(repository, run_id, head_sha, actor, environment)
    return {'environment': policy, 'approval': approval}


def load_risk_policy():
    schema = read(RISK_POLICY_SCHEMA)
    Draft202012Validator.check_schema(schema)
    policy = read(RISK_POLICY)
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(policy)
    except ValidationError as error:
        raise ValueError('Release risk policy fails JSON Schema: ' + error.message) from error
    if policy['repository'] != REPOSITORY:
        raise ValueError('Risk policy repository differs from the release repository')
    known = [risk['id'] for risk in policy['known_risks']]
    if len(known) != len(set(known)):
        raise ValueError('Risk policy contains duplicate risk identifiers')
    missing = set(policy['artifact_publication']['required_disclosures']) - set(known)
    if missing:
        raise ValueError('Risk policy references unknown disclosures: ' + ', '.join(sorted(missing)))
    return policy, RISK_POLICY, sha256_file(RISK_POLICY)


def validate_risk_acceptance(record, version, tag, source_commit, images, scope, today=None):
    if not isinstance(record, dict) or record.get('schema_version') != 1:
        raise ValueError('Risk acceptance record schema is unsupported')
    if record.get('version') != version or record.get('tag') != tag:
        raise ValueError('Risk acceptance identity differs from the release')
    if record.get('source_commit') != source_commit:
        raise ValueError('Risk acceptance source differs from the release')
    if record.get('scope') != scope:
        raise ValueError('Risk acceptance scope must be ' + scope)
    if record.get('status') != 'accepted':
        raise ValueError('Risk acceptance status must be accepted')
    if not isinstance(record.get('owner'), str) or not record['owner'].strip():
        raise ValueError('Risk acceptance requires a named owner')
    if not isinstance(record.get('evidence'), str) or not record['evidence'].strip():
        raise ValueError('Risk acceptance requires evidence')
    try:
        accepted_at = datetime.fromisoformat(record['accepted_at'])
        expires_at = date.fromisoformat(record['expires_at'])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('Risk acceptance dates are missing or malformed') from error
    if expires_at < (today or date.today()):
        raise ValueError('Risk acceptance has expired')
    if accepted_at.date() > (today or date.today()):
        raise ValueError('Risk acceptance date is in the future')
    expected_images = {row['service']: row['digest'] for row in images}
    if record.get('images') != expected_images:
        raise ValueError('Risk acceptance must name the exact nine image digests')
    risk_ids = record.get('risk_ids')
    if not isinstance(risk_ids, list) or not risk_ids or any(not isinstance(item, str) for item in risk_ids):
        raise ValueError('Risk acceptance must reference at least one risk identifier')
    return record


def validate_risk_policy(policy, manifest, qa):
    artifact = policy['artifact_publication']
    summary = {
        'policy': str(RISK_POLICY.relative_to(ROOT).as_posix()),
        'policy_sha256': sha256_file(RISK_POLICY),
        'artifact_publication': {
            'requires_risk_acceptance': artifact['requires_risk_acceptance'],
            'rationale': artifact['rationale'],
            'acceptance': None,
        },
        'production_deployment': policy['production_deployment'],
        'disclosures': [],
    }
    for risk in policy['known_risks']:
        summary['disclosures'].append({
            'id': risk['id'],
            'severity': risk['severity'],
            'status': risk['status'],
            'scope': risk['scope'],
            'owner': risk.get('owner'),
            'review_by': risk.get('review_by'),
            'evidence': risk.get('evidence'),
            'disclosure': risk['disclosure'],
        })
    if artifact['requires_risk_acceptance']:
        path = artifact.get('acceptance_path', 'release-manifests/v{version}/risk-acceptance.json')
        path = path.replace('{version}', manifest['version'])
        acceptance_path = _relative_inside(path, ROOT / 'release-manifests', 'risk acceptance path')
        if not acceptance_path.is_file():
            raise ValueError('Artifact publication requires a risk-acceptance record')
        record = read(acceptance_path)
        validate_risk_acceptance(record, manifest['version'], manifest['tag'], manifest['source_commit'],
                                 manifest['images'], 'artifact_publication')
        summary['artifact_publication']['acceptance'] = {
            'path': path,
            'owner': record['owner'],
            'accepted_at': record['accepted_at'],
            'expires_at': record['expires_at'],
        }
    if not qa['limitations']:
        raise ValueError('QA limitations must be disclosed')
    return summary


def build_release_plan(version, repo_root=ROOT, remote='origin', verify_remote=False,
                       command=run_command):
    manifest_path, manifest, source = load_stable(version)
    manifest_sha = sha256_file(manifest_path)
    qa_path = _relative_inside(manifest['qa_validation']['reference'], ROOT / 'release-manifests',
                               'qa_validation.reference')
    qa = read(qa_path)
    publication_path = _relative_inside(manifest['publication']['image_manifest_path'],
                                        ROOT / 'release-manifests/phase-4',
                                        'publication.image_manifest_path')
    policy, policy_path, policy_sha = load_risk_policy()
    risk = validate_risk_policy(policy, manifest, qa)
    source_ref = verify_source_commit(repo_root, manifest['source_commit'], DEFAULT_BRANCH,
                                      remote=remote, verify_remote=verify_remote, command=command)
    tag = tag_state(repo_root, version, manifest['source_commit'], manifest_sha, remote,
                    verify_remote=verify_remote, command=command)
    return {
        'schema_version': 1,
        'version': version,
        'tag': manifest['tag'],
        'channel': manifest['channel'],
        'repository': manifest['repository'],
        'source_commit': manifest['source_commit'],
        'source_branch': manifest['source_branch'],
        'source_ref': source_ref,
        'manifest_path': manifest_path.relative_to(ROOT).as_posix(),
        'manifest_sha256': manifest_sha,
        'qa_reference': manifest['qa_validation']['reference'],
        'qa_sha256': sha256_file(qa_path),
        'publication_manifest_path': manifest['publication']['image_manifest_path'],
        'publication_sha256': sha256_file(publication_path),
        'publication_workflow_run_id': manifest['publication']['workflow_run_id'],
        'publication_workflow_url': manifest['publication']['workflow_url'],
        'published_at': manifest['publication']['published_at'],
        'images': manifest['images'],
        'limitations': qa['limitations'],
        'tag_state': tag,
        'risk': risk,
        'package_assets': sorted(PACKAGE_FILES),
        'not_a_deployment': True,
    }


def release_notes(plan, manifest, qa, risk):
    lines = [
        '# University Course Management System ' + manifest['tag'],
        '',
        '**This is a stable artifact publication. It is not a production deployment.**',
        '',
        '## Release identity',
        '',
        '| Field | Value |',
        '| --- | --- |',
        '| Repository | `' + manifest['repository'] + '` |',
        '| Version | `' + manifest['version'] + '` |',
        '| Tag | `' + manifest['tag'] + '` |',
        '| Channel | `' + manifest['channel'] + '` |',
        '| Source commit | `' + manifest['source_commit'] + '` |',
        '| Source branch | `' + manifest['source_branch'] + '` |',
        '| Release manifest SHA-256 | `' + plan['manifest_sha256'] + '` |',
        '| RC QA verdict | `' + qa['verdict'] + '` |',
        '| QA environment | `' + qa['environment'] + '` |',
        '| QA evidence | `' + manifest['qa_validation']['reference'] + '` |',
        '',
        '## Publication evidence',
        '',
        'The nine immutable images below were published by protected-main workflow run ' +
        '[`' + manifest['publication']['workflow_run_id'] + '`](' +
        manifest['publication']['workflow_url'] + ') at `' +
        manifest['publication']['published_at'] + '`. The original Phase 4 manifest is ' +
        '`' + manifest['publication']['image_manifest_path'] + '` with SHA-256 `' +
        manifest['publication']['image_manifest_sha256'] + '`. No image was rebuilt, retagged, ' +
        'republished, pulled for execution, or deployed by this release.',
        '',
        '## Immutable images',
        '',
        '| Service | Image | Digest | Runtime digest | Signed attestation |',
        '| --- | --- | --- | --- | --- |',
    ]
    for row in manifest['images']:
        lines.append('| ' + row['service'] + ' | `' + row['image'] + '` | `' + row['digest'] +
                     '` | `' + row['runtime_digest'] + '` | `' +
                     str(row['signed_attestation']).lower() + '` |')
    lines += [
        '',
        'All images are pinned by digest. BuildKit SPDX and SLSA attestation statements are ' +
        'referenced by digest, but `signed_attestation` is `false` for every image. These ' +
        'artifacts are not cryptographically signed and must not be described as signed.',
        '',
        '## ' + qa['tag'] + ' QA acceptance scope',
        '',
        'The accepted source is `' + qa['source_commit'] + '`. The QA record covers the exact ' +
        'nine digests above. Recorded checks:',
        '',
    ]
    for name, value in qa['checks'].items():
        lines.append('- **' + name + '**: ' + value)
    lines += [
        '',
        'Browser acceptance: ' + str(qa['browser']['passed']) + ' passed, ' +
        str(qa['browser']['failed']) + ' failed, ' + str(qa['browser']['skipped']) + ' skipped. ' +
        'Scenarios:',
        '',
    ]
    for scenario in qa['browser']['scenarios']:
        lines.append('- ' + scenario)
    lines += [
        '',
        '## Known limitations and outstanding risks',
        '',
        'The following limitations are retained verbatim from the QA evidence:',
        '',
    ]
    for limitation in qa['limitations']:
        lines.append('- ' + limitation)
    lines += [
        '',
        'The release risk policy additionally discloses:',
        '',
    ]
    for disclosure in risk['disclosures']:
        lines.append('- **' + disclosure['id'] + '** (' + disclosure['severity'] + ', ' +
                     disclosure['status'] + '): ' + disclosure['disclosure'])
    lines += [
        '',
        'Artifact publication risk acceptance required: `' +
        str(risk['artifact_publication']['requires_risk_acceptance']).lower() + '`. ' +
        risk['artifact_publication']['rationale'],
        '',
        'Production deployment risk acceptance required: `' +
        str(risk['production_deployment']['requires_risk_acceptance']).lower() + '`. ' +
        risk['production_deployment']['note'],
        '',
        '## What this release does not establish',
        '',
        '- It does not deploy the application to QA, PROD-like, or production.',
        '- It does not authorize production deployment or expand runtime security scope.',
        '- It does not prove public production readiness or recovery readiness.',
        '- It does not include later `main` changes outside the accepted ' + qa['tag'] + ' source.',
        '',
        '## Verification',
        '',
        'The attached `SHA256SUMS` covers every other attached asset. Verify with:',
        '',
        '```bash',
        'sha256sum -c SHA256SUMS',
        'git rev-parse ' + manifest['tag'] + '^{commit}',
        '```',
        '',
        'On Windows PowerShell:',
        '',
        '```powershell',
        'Get-FileHash -Algorithm SHA256 .\\release-manifest.json, .\\images.env, ' +
        '.\\qa-validation.json, .\\image-manifest.json, .\\RELEASE_NOTES.md, ' +
        '.\\release-evidence.json',
        '```',
        '',
        'The tag must resolve to `' + manifest['source_commit'] + '`. The attached ' +
        '`release-evidence.json` records the verified package hashes and release identity.',
        '',
        '## Release assets',
        '',
    ]
    for name in plan['package_assets']:
        lines.append('- `' + name + '`')
    lines.append('')
    return '\n'.join(lines)


def release_evidence(plan, manifest, qa, risk, file_hashes):
    return {
        'schema_version': 1,
        'release': {
            'repository': manifest['repository'],
            'version': manifest['version'],
            'tag': manifest['tag'],
            'channel': manifest['channel'],
            'source_commit': manifest['source_commit'],
            'source_branch': manifest['source_branch'],
            'manifest_path': plan['manifest_path'],
            'manifest_sha256': plan['manifest_sha256'],
        },
        'qa': {
            'verdict': qa['verdict'],
            'environment': qa['environment'],
            'source_commit': qa['source_commit'],
            'reference': plan['qa_reference'],
            'sha256': plan['qa_sha256'],
            'promotion_eligible': qa['promotion_eligible'],
            'prodlike_deployed': qa['prodlike_deployed'],
            'limitations': qa['limitations'],
        },
        'publication': {
            'workflow_run_id': plan['publication_workflow_run_id'],
            'workflow_url': plan['publication_workflow_url'],
            'published_at': plan['published_at'],
            'image_manifest_path': plan['publication_manifest_path'],
            'image_manifest_sha256': plan['publication_sha256'],
        },
        'images': [{
            'service': row['service'],
            'image': row['image'],
            'tag': row['tag'],
            'digest': row['digest'],
            'runtime_digest': row['runtime_digest'],
            'signed_attestation': row['signed_attestation'],
            'attestations': row['attestations'],
        } for row in manifest['images']],
        'risk': risk,
        'package': {
            'files': file_hashes,
            'checksum_file': 'SHA256SUMS',
            'algorithm': 'sha256',
        },
        'not_a_deployment': True,
        'tag_target': manifest['source_commit'],
    }


def _package_files(directory):
    return {path.name: path for path in Path(directory).iterdir() if path.is_file()}


def build_package(version, output, repo_root=ROOT, command=run_command):
    plan = build_release_plan(version, repo_root=repo_root, verify_remote=False, command=command)
    manifest_path = ROOT / plan['manifest_path']
    manifest = read(manifest_path)
    qa_path = ROOT / plan['qa_reference']
    qa = read(qa_path)
    publication_path = ROOT / plan['publication_manifest_path']
    policy, _, _ = load_risk_policy()
    risk = validate_risk_policy(policy, manifest, qa)
    output = Path(output)
    if output.is_symlink():
        raise ValueError('Release package output must not be a symbolic link')
    if output.exists():
        if not output.is_dir() or any(output.iterdir()):
            raise FileExistsError('Release package output already exists and is not empty')
    output.mkdir(parents=True, exist_ok=True)
    for name, source in (
            ('release-manifest.json', manifest_path),
            ('images.env', manifest_path.parent / 'images.env'),
            ('qa-validation.json', qa_path),
            ('image-manifest.json', publication_path)):
        shutil.copyfile(source, output / name)
    notes = release_notes(plan, manifest, qa, risk)
    (output / 'RELEASE_NOTES.md').write_bytes(notes.encode('utf-8'))
    hashes = {name: sha256_file(output / name) for name in COPY_ASSETS + ('RELEASE_NOTES.md',)}
    evidence = release_evidence(plan, manifest, qa, risk, hashes)
    write_json(output / 'release-evidence.json', evidence)
    hashes['release-evidence.json'] = sha256_file(output / 'release-evidence.json')
    checksums = ''.join(hashes[name] + '  ' + name + '\n' for name in sorted(hashes))
    (output / 'SHA256SUMS').write_bytes(checksums.encode('utf-8'))
    verify_package(version, output, repo_root=repo_root, command=command)
    return {'status': 'package-created', 'directory': str(output), 'plan': plan}


def parse_sha256sums(path):
    text = Path(path).read_text(encoding='utf-8').replace('\r\n', '\n')
    result = {}
    for line in text.splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  ([A-Za-z0-9._-]+)', line)
        if not match:
            raise ValueError('SHA256SUMS contains an invalid line: ' + repr(line))
        name = match.group(2)
        if name in result:
            raise ValueError('SHA256SUMS contains a duplicate entry: ' + name)
        result[name] = match.group(1)
    return result


def verify_package(version, directory, repo_root=ROOT, command=run_command):
    plan = build_release_plan(version, repo_root=repo_root, verify_remote=False, command=command)
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Release package directory is missing or is a symbolic link')
    expected = set(PACKAGE_FILES)
    actual = {path.name for path in directory.iterdir()}
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise ValueError('Release package inventory mismatch; missing=' + str(missing) + ' extra=' + str(extra))
    for name in expected - {'SHA256SUMS'}:
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('Release package asset is missing or is a symbolic link: ' + name)
    checksum_path = directory / 'SHA256SUMS'
    if checksum_path.is_symlink() or not checksum_path.is_file():
        raise ValueError('Release package SHA256SUMS is missing or is a symbolic link')
    checksums = parse_sha256sums(checksum_path)
    if set(checksums) != expected - {'SHA256SUMS'}:
        raise ValueError('SHA256SUMS does not cover exactly the release package assets')
    for name, value in checksums.items():
        if sha256_file(directory / name) != value:
            raise ValueError('Release package asset checksum mismatch: ' + name)
    manifest_path = ROOT / plan['manifest_path']
    if (directory / 'release-manifest.json').read_bytes() != manifest_path.read_bytes():
        raise ValueError('Packaged release manifest differs from the committed manifest')
    if (directory / 'images.env').read_bytes() != (manifest_path.parent / 'images.env').read_bytes():
        raise ValueError('Packaged images.env differs from the committed release images.env')
    qa_path = ROOT / plan['qa_reference']
    if (directory / 'qa-validation.json').read_bytes() != qa_path.read_bytes():
        raise ValueError('Packaged QA evidence differs from the committed QA evidence')
    publication_path = ROOT / plan['publication_manifest_path']
    if (directory / 'image-manifest.json').read_bytes() != publication_path.read_bytes():
        raise ValueError('Packaged publication manifest differs from the original publication')
    manifest = read(manifest_path)
    qa = read(qa_path)
    policy, _, _ = load_risk_policy()
    risk = validate_risk_policy(policy, manifest, qa)
    notes = release_notes(plan, manifest, qa, risk)
    if (directory / 'RELEASE_NOTES.md').read_text(encoding='utf-8') != notes:
        raise ValueError('Release notes do not match the verified release records')
    evidence = read(directory / 'release-evidence.json')
    if evidence.get('release', {}).get('source_commit') != manifest['source_commit']:
        raise ValueError('Release evidence source differs from the release manifest')
    if evidence.get('release', {}).get('manifest_sha256') != plan['manifest_sha256']:
        raise ValueError('Release evidence manifest hash differs from the committed manifest')
    if evidence.get('publication', {}).get('image_manifest_sha256') != plan['publication_sha256']:
        raise ValueError('Release evidence publication hash differs from the original publication')
    if evidence.get('images') != [{
            'service': row['service'], 'image': row['image'], 'tag': row['tag'],
            'digest': row['digest'], 'runtime_digest': row['runtime_digest'],
            'signed_attestation': row['signed_attestation'],
            'attestations': row['attestations']} for row in manifest['images']]:
        raise ValueError('Release evidence image records differ from the release manifest')
    expected_hashes = {name: sha256_file(directory / name) for name in COPY_ASSETS + ('RELEASE_NOTES.md',)}
    if evidence.get('package', {}).get('files') != expected_hashes:
        raise ValueError('Release evidence package hashes differ from the package assets')
    expected_checksums = dict(expected_hashes)
    expected_checksums['release-evidence.json'] = sha256_file(directory / 'release-evidence.json')
    if checksums != expected_checksums:
        raise ValueError('SHA256SUMS differs from the verified package hashes')
    return evidence


def expected_assets(package_directory):
    directory = Path(package_directory)
    return {path.name: {'size': path.stat().st_size, 'sha256': sha256_file(path)}
            for path in directory.iterdir() if path.is_file()}


def verify_release_body(release, package):
    if not isinstance(release, dict):
        raise ValueError('GitHub Release metadata is missing')
    body = release.get('body')
    if not isinstance(body, str):
        raise ValueError('GitHub Release body is missing')
    expected = (Path(package) / 'RELEASE_NOTES.md').read_text(encoding='utf-8')
    if body.replace('\r\n', '\n').strip() != expected.strip():
        raise ValueError('GitHub Release body differs from RELEASE_NOTES.md')


def reconcile_release(release, tag, expected):
    if release is None:
        return {'status': 'absent', 'upload': sorted(expected), 'publish': True}
    if release.get('tagName') != tag:
        raise ValueError('Existing GitHub Release tag differs from ' + tag)
    if release.get('isPrerelease') is not False:
        raise ValueError('Existing GitHub Release is marked prerelease')
    is_draft = release.get('isDraft')
    if is_draft is not True and is_draft is not False:
        raise ValueError('Existing GitHub Release draft state is invalid')
    assets_list = release.get('assets')
    if not isinstance(assets_list, list):
        raise ValueError('Existing GitHub Release asset inventory is missing')
    if any(not isinstance(asset, dict) for asset in assets_list):
        raise ValueError('Existing GitHub Release asset metadata is invalid')
    assets = {asset.get('name'): asset for asset in assets_list}
    if len(assets) != len(assets_list):
        raise ValueError('Existing GitHub Release contains duplicate asset names')
    unexpected = set(assets) - set(expected)
    if unexpected:
        raise ValueError('Existing GitHub Release contains unexpected assets: ' + ', '.join(sorted(unexpected)))
    for name, asset in assets.items():
        if asset.get('size') != expected[name]['size']:
            raise ValueError('Existing GitHub Release asset size differs: ' + name)
        digest = asset.get('digest')
        if digest is not None:
            if not isinstance(digest, str) or not digest.startswith('sha256:'):
                raise ValueError('Existing GitHub Release asset digest is malformed: ' + name)
            if digest[7:] != expected[name]['sha256']:
                raise ValueError('Existing GitHub Release asset digest differs: ' + name)
    missing = sorted(set(expected) - set(assets))
    if is_draft:
        return {'status': 'draft', 'upload': missing, 'publish': True}
    if missing:
        raise ValueError('Published GitHub Release is missing assets: ' + ', '.join(missing))
    return {'status': 'published', 'upload': [], 'publish': False}


def gh_release_view(repository, tag, command=run_command):
    result = command(['gh', 'release', 'view', tag, '--repo', repository, '--json',
                      'tagName,isDraft,isPrerelease,assets,url,body,targetCommitish'], check=False)
    if result.returncode:
        details = (result.stderr or result.stdout).lower()
        if 'not found' in details or 'http 404' in details or 'release not found' in details:
            return None
        raise RuntimeError('Unable to read GitHub Release ' + tag + ': ' +
                           (result.stderr or result.stdout).strip())
    try:
        release = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError('GitHub Release metadata is not valid JSON') from error
    if not isinstance(release, dict):
        raise RuntimeError('GitHub Release metadata is not an object')
    return release


def verify_downloaded_assets(package_directory, assets_directory):
    package_directory = Path(package_directory)
    assets_directory = Path(assets_directory)
    if assets_directory.is_symlink() or not assets_directory.is_dir():
        raise ValueError('Downloaded release assets directory is missing')
    expected = {path.name: path for path in package_directory.iterdir() if path.is_file()}
    actual = {path.name: path for path in assets_directory.iterdir() if path.is_file()}
    if set(actual) != set(expected):
        raise ValueError('Downloaded release asset inventory differs from the package')
    checksum_path = package_directory / 'SHA256SUMS'
    if checksum_path.is_symlink() or not checksum_path.is_file():
        raise ValueError('Package SHA256SUMS is missing or is a symbolic link')
    checksums = parse_sha256sums(checksum_path)
    if set(checksums) != set(expected) - {'SHA256SUMS'}:
        raise ValueError('SHA256SUMS does not cover exactly the release assets')
    for name, path in actual.items():
        if name == 'SHA256SUMS':
            if path.is_symlink() or path.read_bytes() != expected[name].read_bytes():
                raise ValueError('Downloaded release asset differs: ' + name)
            continue
        if path.is_symlink() or sha256_file(path) != checksums[name]:
            raise ValueError('Downloaded release asset checksum mismatch: ' + name)
        if path.read_bytes() != expected[name].read_bytes():
            raise ValueError('Downloaded release asset bytes differ: ' + name)
    return {name: checksums[name] for name in sorted(checksums)}


def download_release_assets(repository, tag, destination, command=run_command):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    result = command(['gh', 'release', 'download', tag, '--repo', repository, '--dir', str(destination)],
                     check=False)
    if result.returncode:
        raise RuntimeError('Unable to download GitHub Release assets: ' +
                           (result.stderr or result.stdout).strip())
    return destination


def publish_release(version, package, repository=REPOSITORY, repo_root=ROOT, remote='origin',
                    execute=False, confirm='', verify_remote=True, command=run_command):
    validate_request(version, dry_run=not execute, confirm=confirm, require_publish=execute)
    plan = build_release_plan(version, repo_root=repo_root, remote=remote,
                              verify_remote=verify_remote, command=command)
    if repository != plan['repository']:
        raise ValueError('Requested repository differs from the release manifest')
    verify_package(version, package, repo_root=repo_root, command=command)
    if not execute:
        return {'status': 'dry-run', 'plan': plan, 'mutations': []}
    require_publication_context(repository)
    state = ensure_tag(repo_root, version, plan['source_commit'], plan['manifest_sha256'],
                       remote=remote, verify_remote=verify_remote, command=command)
    tag = plan['tag']
    expected = expected_assets(package)
    release = gh_release_view(repository, tag, command=command)
    if release is not None:
        verify_release_body(release, package)
    reconciliation = reconcile_release(release, tag, expected)
    if reconciliation['status'] == 'published':
        with tempfile.TemporaryDirectory() as temporary:
            downloaded = download_release_assets(repository, tag, Path(temporary) / 'assets', command=command)
            verify_downloaded_assets(package, downloaded)
        return {'status': 'already-published', 'plan': plan, 'tag': state,
                'release': release, 'mutations': []}
    if reconciliation['status'] == 'absent':
        result = command(['gh', 'release', 'create', tag, '--repo', repository, '--draft',
                          '--verify-tag', '--title',
                          'University Course Management System ' + tag,
                          '--notes-file', str(Path(package) / 'RELEASE_NOTES.md')], check=False)
        if result.returncode:
            release = gh_release_view(repository, tag, command=command)
            if release is None:
                raise RuntimeError('Unable to create draft GitHub Release: ' +
                                   (result.stderr or result.stdout).strip())
            reconciliation = reconcile_release(release, tag, expected)
            if reconciliation['status'] == 'published':
                verify_release_body(release, package)
                with tempfile.TemporaryDirectory() as temporary:
                    downloaded = download_release_assets(repository, tag, Path(temporary) / 'assets',
                                                         command=command)
                    verify_downloaded_assets(package, downloaded)
                return {'status': 'already-published', 'plan': plan, 'tag': state,
                        'release': release, 'mutations': []}
            if reconciliation['status'] != 'draft':
                raise RuntimeError('Concurrent GitHub Release state is not a safe draft: ' +
                                   reconciliation['status'])
        release = gh_release_view(repository, tag, command=command)
        verify_release_body(release, package)
        reconciliation = reconcile_release(release, tag, expected)
    if reconciliation['upload']:
        result = command(['gh', 'release', 'upload', tag, '--repo', repository,
                          *[str(Path(package) / name) for name in reconciliation['upload']]], check=False)
        if result.returncode:
            raise RuntimeError('Unable to upload release assets; draft release was not published: ' +
                               (result.stderr or result.stdout).strip())
    with tempfile.TemporaryDirectory() as temporary:
        downloaded = download_release_assets(repository, tag, Path(temporary) / 'assets', command=command)
        verify_downloaded_assets(package, downloaded)
    release = gh_release_view(repository, tag, command=command)
    verify_release_body(release, package)
    reconciliation = reconcile_release(release, tag, expected)
    if reconciliation['status'] != 'draft' or reconciliation['upload']:
        raise ValueError('Draft release did not reach a complete, verified state')
    result = command(['gh', 'release', 'edit', tag, '--repo', repository,
                      '--draft=false', '--prerelease=false'], check=False)
    if result.returncode:
        raise RuntimeError('Unable to publish verified draft release: ' +
                           (result.stderr or result.stdout).strip())
    release = gh_release_view(repository, tag, command=command)
    verify_release_body(release, package)
    reconciliation = reconcile_release(release, tag, expected)
    if reconciliation['status'] != 'published' or reconciliation['upload']:
        raise ValueError('Published release did not reach the verified final state')
    with tempfile.TemporaryDirectory() as temporary:
        downloaded = download_release_assets(repository, tag, Path(temporary) / 'assets', command=command)
        verify_downloaded_assets(package, downloaded)
    return {'status': 'published', 'plan': plan, 'tag': state, 'release': release,
            'mutations': ['tag', 'draft-release', 'assets', 'publication']}


def verify_published(version, package, assets_directory, release_json, allow_draft=False,
                     verify_remote=False):
    plan = build_release_plan(version, verify_remote=False)
    verify_package(version, package)
    manifest_path, manifest, _ = load_stable(version)
    tag = 'v' + version
    tag_result = tag_state(ROOT, version, manifest['source_commit'], plan['manifest_sha256'],
                           verify_remote=verify_remote)
    if tag_result['local'] is None:
        raise ValueError('Published release tag is missing')
    if verify_remote and tag_result['status'] != 'matching':
        raise ValueError('Published release remote tag is not the verified annotated tag')
    release = read(release_json)
    if release.get('tagName') != tag:
        raise ValueError('GitHub Release tag differs from ' + tag)
    verify_release_body(release, package)
    if not allow_draft and release.get('isDraft') is not False:
        raise ValueError('GitHub Release is still a draft')
    if release.get('isPrerelease') is not False:
        raise ValueError('Stable GitHub Release must not be marked prerelease')
    expected = expected_assets(package)
    reconciliation = reconcile_release(release, tag, expected)
    if not allow_draft and reconciliation['status'] != 'published':
        raise ValueError('GitHub Release is not published with the complete asset set')
    checksums = verify_downloaded_assets(package, assets_directory)
    return {
        'schema_version': 1,
        'status': 'verified',
        'release': {
            'repository': manifest['repository'],
            'version': version,
            'tag': tag,
            'source_commit': manifest['source_commit'],
            'manifest_sha256': plan['manifest_sha256'],
            'workflow_run_id': plan['publication_workflow_run_id'],
            'workflow_url': plan['publication_workflow_url'],
            'url': release.get('url'),
        },
        'tag': tag_result,
        'assets': checksums,
        'release_notes_sha256': sha256_file(Path(package) / 'RELEASE_NOTES.md'),
        'qa_sha256': plan['qa_sha256'],
        'publication_sha256': plan['publication_sha256'],
        'images': [{'service': row['service'], 'digest': row['digest'],
                    'runtime_digest': row['runtime_digest']} for row in manifest['images']],
        'not_a_deployment': True,
    }


def validate_environment(payload, environment=RELEASE_ENVIRONMENT):
    if not isinstance(payload, dict) or payload.get('name') != environment:
        raise ValueError('GitHub Environment is missing or has an unexpected name')
    rules = payload.get('protection_rules')
    if not isinstance(rules, list) or not rules:
        raise ValueError('GitHub Environment has no protection rules. Configure '
                         'Settings > Environments > ' + environment + ' with the repository '
                         'owner as required reviewer and protected branches.')
    reviewers = []
    review_rule = None
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get('type'), str):
            raise ValueError('GitHub Environment protection rule metadata is invalid')
        if rule.get('type') == 'required_reviewers':
            review_rule = rule
            reviewers = rule.get('reviewers') or []
            break
    if not reviewers:
        raise ValueError('GitHub Environment has no required reviewers; configure '
                         'Settings > Environments > ' + environment)
    for reviewer in reviewers:
        if not isinstance(reviewer, dict):
            raise ValueError('GitHub Environment reviewer metadata is invalid')
        if reviewer.get('type') not in ('User', 'Team') or not reviewer.get('reviewer'):
            raise ValueError('GitHub Environment reviewer metadata is invalid')
    if review_rule.get('prevent_self_review') is not False:
        raise ValueError('GitHub Environment must allow owner self-review under the selected release policy')
    owner = REPOSITORY.split('/', 1)[0]
    if not any(reviewer['type'] == 'User' and
               isinstance(reviewer['reviewer'], dict) and
               reviewer['reviewer'].get('login', '').lower() == owner.lower()
               for reviewer in reviewers):
        raise ValueError('GitHub Environment must include the repository owner as a required reviewer')
    branches = payload.get('deployment_branch_policy')
    if not isinstance(branches, dict) or branches.get('protected_branches') is not True:
        raise ValueError('GitHub Environment must restrict publication to protected branches')
    return {
        'environment': environment,
        'required_reviewers': len(reviewers),
        'prevent_self_review': False,
        'can_admins_bypass': payload.get('can_admins_bypass'),
        'protection_rule_types': sorted(rule.get('type') for rule in rules),
    }


def validate_run_approval(run, reviews, run_id, head_sha, actor, environment=RELEASE_ENVIRONMENT):
    """Require a recorded owner approval for this exact, first-attempt workflow run."""
    if not isinstance(run, dict) or run.get('id') != int(run_id):
        raise ValueError('Workflow run metadata does not match the current run ID')
    if (run.get('event') != 'workflow_dispatch' or run.get('head_branch') != DEFAULT_BRANCH or
            run.get('head_sha') != head_sha or run.get('run_attempt') != 1 or
            not isinstance(run.get('actor'), dict) or run['actor'].get('login') != actor):
        raise ValueError('Workflow run identity, source or attempt differs from the current job')
    if not isinstance(reviews, list):
        raise ValueError('Workflow run approval history is unavailable')
    matching = [review for review in reviews if isinstance(review, dict) and
                isinstance(review.get('environments'), list) and
                any(isinstance(item, dict) and item.get('name') == environment
                    for item in review['environments'])]
    if not matching:
        raise ValueError('Current workflow run has no recorded ' + environment + ' approval')
    owner = REPOSITORY.split('/', 1)[0]
    if any(review.get('state') != 'approved' or
           not isinstance(review.get('user'), dict) or
           review['user'].get('login', '').lower() != owner.lower()
           for review in matching):
        raise ValueError('Current workflow run lacks an explicit approval by the repository owner')
    return {'run_id': int(run_id), 'run_attempt': 1, 'environment': environment,
            'state': 'approved', 'reviewer': owner, 'review_count': len(matching)}


def github_get_json(repository, path, token=None, api_url='https://api.github.com'):
    token = token or os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
    if not token:
        raise ValueError('A GitHub token is required to verify release approval')
    url = api_url.rstrip('/') + '/repos/' + repository + '/' + path.lstrip('/')
    request = urllib.request.Request(url, headers={
        'Accept': 'application/vnd.github+json',
        'Authorization': 'Bearer ' + token,
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'ucm-release-pipeline',
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise ValueError('Unable to read GitHub ' + path + ' (HTTP ' + str(error.code) +
                         '); provide a token with Actions read access') from error
    except urllib.error.URLError as error:
        raise ValueError('Unable to read GitHub ' + path + ': ' + str(error.reason)) from error
    except json.JSONDecodeError as error:
        raise ValueError('GitHub ' + path + ' response is not valid JSON') from error


def fetch_environment(repository, environment=RELEASE_ENVIRONMENT, token=None,
                      api_url='https://api.github.com'):
    payload = github_get_json(repository, 'environments/' + environment, token, api_url)
    return validate_environment(payload, environment)


def fetch_run_approval(repository, run_id, head_sha, actor,
                       environment=RELEASE_ENVIRONMENT, token=None,
                       api_url='https://api.github.com'):
    if not isinstance(run_id, str) or not re.fullmatch(r'[1-9][0-9]*', run_id):
        raise ValueError('Workflow run ID must be numeric')
    path = 'actions/runs/' + run_id
    run = github_get_json(repository, path, token, api_url)
    reviews = github_get_json(repository, path + '/approvals', token, api_url)
    return validate_run_approval(run, reviews, run_id, head_sha, actor, environment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=[
        'create-rc', 'validate', 'stable-plan', 'validate-request', 'package',
        'verify-package', 'notes', 'publish', 'verify-published', 'environment-check'])
    parser.add_argument('--version')
    parser.add_argument('--publication', type=Path)
    parser.add_argument('--manifest-artifact-url')
    parser.add_argument('--evidence-artifact-url')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--assets', type=Path)
    parser.add_argument('--release-json', type=Path)
    parser.add_argument('--evidence-out', type=Path)
    parser.add_argument('--repository', default=REPOSITORY)
    parser.add_argument('--environment', default=RELEASE_ENVIRONMENT)
    parser.add_argument('--remote', default='origin')
    parser.add_argument('--verify-remote', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--require-publish', action='store_true')
    parser.add_argument('--confirm', default='')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--allow-draft', action='store_true')
    args = parser.parse_args()
    if args.action == 'create-rc':
        create_rc(args.version, args.publication, args.manifest_artifact_url, args.evidence_artifact_url)
    elif args.action == 'validate':
        if not args.manifest:
            parser.error('validate requires --manifest')
        validate(read(args.manifest), args.manifest)
    elif args.action == 'stable-plan':
        print(json.dumps(build_release_plan(args.version, remote=args.remote,
                                            verify_remote=args.verify_remote), indent=2))
    elif args.action == 'validate-request':
        if args.dry_run and args.publish:
            parser.error('--dry-run and --publish are mutually exclusive')
        print(json.dumps(validate_request(args.version, dry_run=not args.publish,
                                          confirm=args.confirm,
                                          require_publish=args.require_publish), indent=2))
    elif args.action == 'package':
        print(json.dumps(build_package(args.version, args.output), indent=2))
    elif args.action == 'verify-package':
        print(json.dumps(verify_package(args.version, args.directory), indent=2))
    elif args.action == 'notes':
        manifest_path, manifest, _ = load_stable(args.version)
        qa = read(ROOT / manifest['qa_validation']['reference'])
        policy, _, _ = load_risk_policy()
        risk = validate_risk_policy(policy, manifest, qa)
        plan = build_release_plan(args.version, verify_remote=False)
        notes = release_notes(plan, manifest, qa, risk)
        if args.output:
            args.output.write_bytes(notes.encode('utf-8'))
        else:
            print(notes)
    elif args.action == 'publish':
        print(json.dumps(publish_release(args.version, args.directory, repository=args.repository,
                                         remote=args.remote, execute=args.execute,
                                         confirm=args.confirm), indent=2))
    elif args.action == 'verify-published':
        result = verify_published(args.version, args.directory, args.assets, args.release_json,
                                  allow_draft=args.allow_draft, verify_remote=args.verify_remote)
        if args.evidence_out:
            write_json(args.evidence_out, result)
        print(json.dumps(result, indent=2))
    else:
        print(json.dumps(require_publication_context(args.repository, args.environment), indent=2))


if __name__ == '__main__':
    main()
