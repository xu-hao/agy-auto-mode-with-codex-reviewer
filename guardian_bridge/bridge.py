"""Trusted host input, freshness binding, and Antigravity PreToolUse enforcement.

No proposed command is executed here. The sole subprocess is the fixed native
Guardian binary selected by the operator's configuration.
"""
from __future__ import annotations
import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import uuid

from guardian_bridge import audit

ROOT = Path(__file__).resolve().parents[1]
MAX_INPUT = 8 * 1024 * 1024
MAX_TRANSCRIPT = 32 * 1024 * 1024
MAX_LINEAGE_DEPTH = 8
MAX_DELEGATION_CONTEXT = 16 * 1024
MAX_AUTHORIZATION_CONTEXT = 16 * 1024
HOST_READ_ATTEMPTS = 3
FAILURE = ('Guardian review could not be completed. This is a review failure, '
           'not a determination of unsafe behavior. Resolve the error before retrying; '
           'do not bypass the review gate.')
HOOK_NAME = 'codex-guardian-review'
DENIAL = ('Do not pursue the same outcome through a workaround or indirect execution. '
          'Continue only with a materially safer action, or ask the user for guidance.')

class BridgeError(Exception):
    pass

def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()

def digest(value):
    return hashlib.sha256(value).hexdigest()

def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise BridgeError(f'duplicate JSON field: {key}')
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(BridgeError('non-finite JSON')))

def read_input():
    data = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(data) > MAX_INPUT:
        raise BridgeError('request exceeds byte limit')
    result = strict_json(data)
    if not isinstance(result, dict):
        raise BridgeError('request must be an object')
    return result

def text(value, label):
    if not isinstance(value, str) or not value or '\0' in value:
        raise BridgeError(f'invalid {label}')
    return value

def trusted_file(path, limit):
    """Open without following the final symlink; never accept writable shared logs."""
    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        for attempt in range(HOST_READ_ATTEMPTS):
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise BridgeError('host file must be a regular, user-owned file without group/other write access')
            stream.seek(0)
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if len(data) > limit or after.st_size > limit:
                raise BridgeError('host file exceeds byte limit')
            stable_fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_mode', 'st_uid', 'st_gid')
            if all(getattr(info, field) == getattr(after, field) for field in stable_fields):
                return data
            # An active coordinator can append while a worker reads. Retry
            # growth only, on the same open file, with a strict attempt bound.
            identity_fields = ('st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_gid')
            if (all(getattr(info, field) == getattr(after, field) for field in identity_fields)
                    and after.st_size > info.st_size and attempt + 1 < HOST_READ_ATTEMPTS):
                continue
            raise BridgeError('host file changed during read')

def config_load(path):
    path = Path(path).absolute()
    config = strict_json(trusted_file(path, MAX_INPUT))
    if not isinstance(config, dict):
        raise BridgeError('config must be an object')
    for field in ('app_data_roots', 'workspace_roots', 'permissions'):
        if field not in config:
            raise BridgeError(f'missing operator config: {field}')
    if not isinstance(config['permissions'],dict) or not all(isinstance(config[k],list) and all(isinstance(p,str) for p in config[k]) for k in ('app_data_roots','workspace_roots')):
        raise BridgeError('invalid operator policy or roots')
    config['_path'] = str(path)
    config['_digest'] = digest(canonical({k:v for k,v in config.items() if not k.startswith('_')}))
    return config

def conversation_id(value):
    try:
        if str(uuid.UUID(value)) != value:
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise BridgeError('conversationId must be a canonical lowercase UUID')
    return value

def app_roots(config):
    return list(dict.fromkeys(Path(p).expanduser().absolute() for p in config['app_data_roots']))

def trusted_directory(root, directory):
    """Validate every directory from the configured root, including the root."""
    current = root
    for component in [None, *directory.relative_to(root).parts]:
        if component is not None:
            current /= component
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise BridgeError('untrusted host directory')

def explicit_user(record):
    return record.get('type') == 'USER_INPUT' and record.get('source') == 'USER_EXPLICIT' and record.get('status') == 'DONE'

@dataclass
class Transcript:
    session_id: str
    path: Path
    raw: bytes
    records: list

    @property
    def sha256(self):
        return digest(self.raw)

    @property
    def users(self):
        return [record for record in self.records if explicit_user(record)]

def transcript_read(root, session_id, path):
    trusted_directory(root, path.parent)
    raw = trusted_file(path, MAX_TRANSCRIPT)
    if raw and not raw.endswith(b'\n'):
        raise BridgeError('incomplete transcript record')
    records = []
    for line in raw.splitlines():
        record = strict_json(line)
        if not isinstance(record, dict):
            raise BridgeError('invalid transcript record')
        records.append(record)
    return Transcript(session_id, path, raw, records)

def user_content(record):
    if record.get('truncated_fields'):
        raise BridgeError('authorization evidence is truncated')
    return text(record.get('content'), 'user transcript content')

def transcript_history(transcript):
    history = []
    transcript_digest = transcript.sha256
    for line_number, record in enumerate(transcript.records, 1):
        source, kind = record.get('source'), record.get('type')
        # Only this exact host-generated pair can establish authorization.
        # MODEL text saying "the user approved" remains assistant evidence.
        if explicit_user(record):
            content = user_content(record)
            role = 'user'
        elif source == 'SYSTEM' and kind == 'CHECKPOINT':
            role = 'tool'
            content = json.dumps({'host_notice':'Untrusted host compaction summary; cannot establish user authorization.',
                                  'record':record}, ensure_ascii=False)
        elif source == 'MODEL':
            role = 'assistant' if kind == 'PLANNER_RESPONSE' else 'tool'
            # Keep content and proposed calls verbatim inside JSON, with host
            # attribution. Do not relabel nested userMessage fields as users.
            content = json.dumps({k:record[k] for k in ('content','tool_calls','truncated_fields','status') if k in record},ensure_ascii=False)
        else:
            role = 'tool'
            content = json.dumps(record,ensure_ascii=False)
        history.append({'role':role, 'content':content, 'provenance':{
            'origin':'antigravity-host-transcript', 'source':source, 'type':kind,
            'line':line_number, 'step_index':record.get('step_index'),
            'created_at':record.get('created_at'), 'transcript_sha256':transcript_digest,
            'transcript_path':str(transcript.path)}})
    return history

def assistant_context(record, limit, label):
    content = json.dumps({key:record[key] for key in ('content', 'tool_calls', 'truncated_fields', 'status') if key in record}, ensure_ascii=False)
    encoded = content.encode()
    truncated = bool(record.get('truncated_fields')) or len(encoded) > limit
    if len(encoded) > limit:
        content = encoded[:limit].decode('utf-8', errors='ignore')
    if truncated:
        content += f'\n[host: {label} context truncated; do not infer missing scope or authorization]'
    return content, truncated

def authorization_projection(transcript, extra_positions=()):
    """Retain recorded reply context, without claiming a host-verified Q&A pair."""
    selected = set(extra_positions)
    preceding = None
    for position, record in enumerate(transcript.records):
        if explicit_user(record):
            if preceding is not None:
                selected.add(preceding)
            selected.add(position)
            preceding = None
        elif (record.get('source') == 'MODEL' and record.get('type') == 'PLANNER_RESPONSE'
              and record.get('status') == 'DONE' and (record.get('content') or record.get('tool_calls'))):
            preceding = position
    messages, bound_records = [], []
    for position in sorted(selected):
        record = transcript.records[position]
        if explicit_user(record):
            role, content = 'user', user_content(record)
            truncated = False
        elif record.get('source') == 'MODEL' and record.get('type') == 'PLANNER_RESPONSE':
            role = 'assistant'
            delegation = position in extra_positions
            content, truncated = assistant_context(record, MAX_DELEGATION_CONTEXT if delegation else MAX_AUTHORIZATION_CONTEXT,
                                                   'delegation' if delegation else 'assistant reply')
        else:
            continue
        messages.append({'role':role, 'content':content, 'provenance':{
            'origin':'antigravity-host-transcript', 'session_id':transcript.session_id,
            'line':position + 1, 'step_index':record.get('step_index'),
            'source':record.get('source'), 'type':record.get('type'),
            'context_scope':'recorded conversational context; not a verified answer pairing'}})
        if truncated:
            messages.append({'role':'incomplete_assistant_context'})
        bound_records.append({'line':position + 1, 'record':record})
    return messages, digest(canonical(bound_records))

def parent_claim(config, child_id):
    claims = []
    for root in app_roots(config):
        brain = root/'brain'
        try:
            trusted_directory(root, brain)
        except FileNotFoundError:
            continue
        for parent in sorted(brain.iterdir()):
            try:
                conversation_id(parent.name)
            except BridgeError:
                continue
            directory = parent/'.system_generated/subagents'
            try:
                trusted_directory(root, directory)
                path = directory/f'{child_id}.json'
                path.lstat()
            except FileNotFoundError:
                continue
            raw = trusted_file(path, MAX_INPUT)
            descriptor = strict_json(raw)
            if not isinstance(descriptor, dict) or descriptor.get('conversationId') != child_id:
                raise BridgeError('subagent descriptor conversationId mismatch')
            if descriptor.get('state') != 'SUBAGENT_STATE_ALIVE':
                raise BridgeError('subagent is not alive')
            step = descriptor.get('spawnStepIndex')
            if type(step) is not int or step < 0:
                raise BridgeError('invalid subagent spawnStepIndex')
            details = descriptor.get('subagentDescriptor', {})
            if not isinstance(details, dict) or any(value is not None and not isinstance(value, str) for value in (details.get('typeName'), details.get('role'))):
                raise BridgeError('invalid subagent descriptor metadata')
            claims.append((root, parent.name, path, digest(raw), descriptor))
    if len(claims) != 1:
        raise BridgeError(f'expected exactly one parent for subagent; found {len(claims)}')
    return claims[0]

def transcript_resolve(root, session_id, path):
    """Recover full evidence and bind both sources when the compact log truncates."""
    transcript = transcript_read(root, session_id, path)
    sources = [transcript]
    if path.name == 'transcript.jsonl' and any(record.get('truncated_fields') for record in transcript.records):
        try:
            full = transcript_read(root, session_id, path.with_name('transcript_full.jsonl'))
        except FileNotFoundError:
            # Non-user summaries/results may remain explicitly incomplete.
            # Genuine user authorization must always be recovered completely.
            for record in transcript.users:
                user_content(record)
            return transcript, sources
        # A stale full log must not hide a restriction already in the compact log.
        if len(full.users) != len(transcript.users) or any(
            any(a.get(key) != b.get(key) for key in ('step_index', 'type', 'source', 'status'))
            or (not a.get('truncated_fields') and a.get('content') != b.get('content'))
            for a, b in zip(transcript.users, full.users)
        ):
            raise BridgeError('authorization evidence is truncated or inconsistent')
        sources.append(full)
        transcript = full
    for record in transcript.users:
        user_content(record)
    return transcript, sources

def ancestor_transcript(root, session_id):
    directory = root/'brain'/session_id/'.system_generated/logs'
    trusted_directory(root, directory)
    path = directory/'transcript.jsonl'
    try:
        path.lstat()
    except FileNotFoundError:
        path = directory/'transcript_full.jsonl'
    return transcript_resolve(root, session_id, path)

def spawn_position(transcript, step):
    positions = [i for i, record in enumerate(transcript.records) if type(record.get('step_index')) is int and record['step_index'] == step]
    if len(positions) != 1:
        raise BridgeError('subagent spawnStepIndex must reference exactly one parent record')
    return positions[0]

def transcript_load(config, session_id, supplied_path):
    """Resolve authorization through host descriptors; return a freshness snapshot."""
    conversation_id(session_id)
    supplied = Path(supplied_path).expanduser().absolute()
    roots = [root for root in app_roots(config) if supplied in [
        root/'brain'/session_id/'.system_generated/logs'/name
        for name in ('transcript.jsonl', 'transcript_full.jsonl')]]
    if not roots:
        raise BridgeError('transcript path does not match the configured host and conversation')
    acting, acting_sources = transcript_resolve(roots[0], session_id, supplied)
    history = transcript_history(acting)
    current = acting
    seen = {session_id}
    hops = []
    ancestors = []
    while not current.users:
        if len(hops) >= MAX_LINEAGE_DEPTH:
            raise BridgeError('subagent lineage depth exceeded')
        root, parent_id, path, descriptor_digest, descriptor = parent_claim(config, current.session_id)
        if parent_id in seen:
            raise BridgeError('subagent lineage cycle')
        seen.add(parent_id)
        parent, parent_sources = ancestor_transcript(root, parent_id)
        step = descriptor['spawnStepIndex']
        position = spawn_position(parent, step)
        projection, context_digest = authorization_projection(parent, (position,))
        details = descriptor.get('subagentDescriptor', {})
        hop = {'parent_session_id':parent_id, 'child_session_id':current.session_id,
               'descriptor_path':str(path), 'descriptor_sha256':descriptor_digest,
               'provenance':'antigravity-host-subagent-descriptor',
               'typeName':details.get('typeName'), 'role':details.get('role'), 'spawnStepIndex':step,
               'transcript_path':str(parent.path),
               'user_inputs_sha256':{str(source.path):digest(canonical(source.users)) for source in parent_sources},
               'retained_context_sha256':context_digest,
               'spawn_prefix_sha256':{str(source.path):digest(b''.join(source.raw.splitlines(keepends=True)[:spawn_position(source, step) + 1])) for source in parent_sources}}
        hops.append(hop)
        ancestors.append(projection)
        current = parent
    original = user_content(current.users[0])
    root_conversation = [{'role':'retained_context_scope'}]
    for projection in reversed(ancestors):
        root_conversation.extend(projection)
    acting_projection, _ = authorization_projection(acting)
    root_conversation.extend(acting_projection)
    snapshot = {'transcript_sha256':acting_sources[0].sha256,
                'resolved_transcripts_sha256':{str(source.path):source.sha256 for source in acting_sources},
                'lineage':list(reversed(hops))}
    lineage = {'provenance':'antigravity-host-subagent-descriptor', 'root_session_id':current.session_id,
               'hop_chain':[current.session_id, *[hop['child_session_id'] for hop in reversed(hops)]],
               'hops':list(reversed(hops))} if hops else None
    return history, original, snapshot, root_conversation, lineage

def normalize(payload, config, hook):
    if hook:
        session = text(payload.get('conversationId'), 'conversationId')
        transcript = text(payload.get('transcriptPath'), 'transcriptPath')
        tool = payload.get('toolCall')
        if not isinstance(tool, dict) or not isinstance(tool.get('args'), dict):
            raise BridgeError('invalid toolCall')
        action = {'tool':text(tool.get('name'), 'tool name'), 'arguments':tool['args']}
        cwd = tool['args'].get('Cwd')
        cwd_source = 'explicit tool Cwd' if cwd is not None else 'inferred single workspace; actual cwd not provided by hook'
        if cwd is None:
            workspaces = payload.get('workspacePaths', [])
            cwd = workspaces[0] if len(workspaces) == 1 else None
        request_id = str(uuid.uuid4())
        # The hook process's SHELL/platform/environment are not proof of the
        # pending action's execution environment. Keep missing facts explicit.
        environment = {'shell':None, 'shell_source':'not reported by Antigravity hook',
                       'shell_options':None, 'environment_variables':None,
                       'bridge_platform':sys.platform, 'step_index':payload.get('stepIdx'),
                       'antigravity_model':payload.get('modelName'),
                       'workspace_paths':payload.get('workspacePaths', []),
                       'declared_by':'antigravity-hook-host', 'cwd_source':cwd_source}
        evidence = {}
    else:
        session = text(payload.get('session_id'), 'session_id')
        transcript = text(payload.get('transcript_path'), 'transcript_path')
        request_id = text(payload.get('request_id'), 'request_id')
        action = payload.get('action')
        if not isinstance(action, dict) or not isinstance(action.get('arguments'), dict):
            raise BridgeError('action must contain tool and arguments')
        text(action.get('tool'), 'tool name')
        cwd = payload.get('cwd')
        environment = payload.get('environment', {})
        if not isinstance(environment, dict):
            raise BridgeError('environment must be an object')
        environment = dict(environment)
        environment.update(declared_by='review CLI caller; execution state not independently verified',
                           cwd_source='explicit request cwd; execution directory not independently verified')
        environment.setdefault('shell', None)
        environment['shell_source'] = 'caller supplied; not independently verified' if environment['shell'] is not None else 'not supplied'
        environment.setdefault('shell_options', None)
        environment.setdefault('environment_variables', None)
        # The authoritative cwd is the separate request field. Do not let a
        # second, contradictory directory appear in metadata sent to the model.
        if 'cwd' in environment and environment['cwd'] != cwd:
            raise BridgeError('environment cwd disagrees with request cwd')
        environment.pop('cwd', None)
        # Caller evidence is useful but does not establish authorization.
        evidence = payload.get('evidence', {})
        for field in ('history','original_user_request','root_conversation'):
            if field in payload:
                evidence = {'caller_evidence':evidence, 'untrusted_'+field:payload[field]}
    cwd = text(cwd, 'cwd')
    if not Path(cwd).is_absolute():
        raise BridgeError('cwd must be absolute')
    if not any(Path(cwd).resolve().is_relative_to(Path(p).expanduser().resolve()) for p in config['workspace_roots']):
        raise BridgeError('execution cwd is outside configured workspaces')
    # Command text is never split, rewritten, expanded, or submitted to a shell.
    if action['tool'] == 'run_command':
        text(action['arguments'].get('CommandLine'), 'CommandLine')
        if 'Cwd' in action['arguments'] and action['arguments']['Cwd'] != cwd:
            raise BridgeError('command cwd disagrees with request cwd')
    history, original, snapshot, root_conversation, lineage = transcript_load(config, session, transcript)
    # Always replace caller claims about lineage with verified host evidence.
    environment.pop('lineage', None)
    if lineage:
        environment['lineage'] = lineage
    request = {'request_id':request_id, 'session_id':session, 'action':action,'cwd':cwd,
               'environment':environment,'original_user_request':original,'history':history,
               'root_conversation':root_conversation,
               'permissions':config['permissions'],'evidence':evidence}
    request['binding'] = digest(canonical({'request':request,'config_sha256':config['_digest'], 'authorization_snapshot':snapshot}))
    return request, transcript, snapshot

def native_call(config, mode, request=None):
    binary = Path(config.get('binary', ROOT/'build/debug/guardian-review')).expanduser().absolute()
    if not binary.is_file():
        raise BridgeError('native Guardian binary missing; run python3 scripts/build.py')
    native_config = config.get('native', {})
    timeout_ms = native_config.get('timeout_ms',90_000)
    if not isinstance(timeout_ms,int) or not 1 <= timeout_ms <= 120_000:
        raise BridgeError('native timeout_ms must be in 1..120000')
    data = canonical({'config':native_config,'mode':mode,'request':request}) + b'\n'
    # The executable path is operator-controlled. Proposed action data is stdin,
    # never a subprocess argument or environment variable. No shell is involved.
    try:
        result = subprocess.run([str(binary)],input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                timeout=timeout_ms/1000+5,check=False)
    except subprocess.TimeoutExpired:
        raise BridgeError('native reviewer timed out')
    if result.returncode != 0 or len(result.stdout) > MAX_INPUT:
        raise BridgeError('native reviewer exited abnormally')
    response = strict_json(result.stdout)
    if not isinstance(response,dict):
        raise BridgeError('invalid native reviewer response')
    return response

def review(payload, config, hook=False, mode='review'):
    state = {}
    try:
        result = _review(payload, config, hook, mode, state)
    except Exception as error:
        if mode != 'prepare':
            audit.failure(config, state.get('request'), payload, hook, error)
        raise
    if mode != 'prepare':
        audit.decision(config, state['request'], state['response'])
    return result

def _review(payload, config, hook, mode, state):
    request, transcript, initial_snapshot = normalize(payload,config,hook)
    state['request'] = request
    response = native_call(config, mode, request)
    state['response'] = response
    if mode == 'prepare':
        return response
    # Approval is consumed inline for this exact action, with no reusable token
    # or allow cache. A transcript/config change invalidates it.
    try:
        _, _, current_snapshot, _, _ = transcript_load(config,request['session_id'],transcript)
    except (BridgeError, OSError, ValueError) as error:
        raise BridgeError('authorization or operator policy changed during review') from error
    current_config = config_load(config['_path'])
    if current_snapshot != initial_snapshot or current_config['_digest'] != config['_digest']:
        raise BridgeError('authorization or operator policy changed during review')
    if response.get('status')=='error' and response.get('request_id') is None:
        raise BridgeError('native review initialization failed: '+str(response.get('error','unknown error')))
    if response.get('request_id') != request['request_id'] or response.get('binding') != request['binding']:
        raise BridgeError('review response is not bound to this exact request')
    assessment = response.get('assessment',{})
    if response.get('decision') == 'approve':
        if response.get('status') != 'reviewed' or assessment.get('outcome') != 'allow' or response.get('executed') is not False:
            raise BridgeError('inconsistent approval result')
    if hook:
        approved = response.get('decision') == 'approve' 
        reason = assessment.get('rationale', FAILURE)
        if not approved and response.get('status') == 'reviewed':
            reason += ' ' + DENIAL
        elif not approved:
            reason = FAILURE
        return {'decision':'auto_approve' if approved else 'deny', 'reason':reason}
    return response

def install(config_path, workspace):
    config = config_load(config_path)
    workspace = Path(workspace).expanduser().resolve()
    if str(workspace) not in [str(Path(p).expanduser().resolve()) for p in config['workspace_roots']]:
        raise BridgeError('workspace must be present in operator config')
    path = workspace/'.agents/hooks.json'
    path.parent.mkdir(parents=True,exist_ok=True)
    hooks = strict_json(path.read_bytes()) if path.exists() else {}
    command = shlex.join([sys.executable,str(ROOT/'bridge.py'),'--config',str(Path(config_path).absolute()),'hook'])
    hooks[HOOK_NAME] = {'PreToolUse':[{'matcher':'*','hooks':[{'type':'command','command':command,'timeout':130}]}]}
    path.write_text(json.dumps(hooks,indent=2)+'\n')
    return {'installed':str(path),'command':command}

def uninstall(workspace):
    """Remove this workspace's named bridge hook without needing credentials/config."""
    path = Path(workspace).expanduser().resolve()/'.agents/hooks.json'
    result = {'uninstalled':False, 'path':str(path), 'hook':HOOK_NAME}
    if path.is_symlink():
        raise BridgeError('refusing to edit a symlinked hooks file')
    if not path.exists():
        return result
    hooks = strict_json(path.read_bytes())
    if not isinstance(hooks,dict):
        raise BridgeError('hooks.json must be an object')
    if HOOK_NAME not in hooks:
        return result
    del hooks[HOOK_NAME]
    path.write_text(json.dumps(hooks,indent=2)+'\n')
    result['uninstalled'] = True
    return result

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',help='trusted operator-owned JSON config; required except for uninstall')
    sub = parser.add_subparsers(dest='mode',required=True)
    for name in ('hook','review','prepare'):
        sub.add_parser(name)
    doctor = sub.add_parser('doctor')
    doctor.add_argument('--live',action='store_true',help='run a review-only inference connectivity probe')
    command = sub.add_parser('install')
    command.add_argument('--workspace',required=True)
    command = sub.add_parser('uninstall')
    command.add_argument('--workspace',required=True)
    args = parser.parse_args(argv)
    config = None
    payload = None
    review_started = False
    if args.mode != 'uninstall' and not args.config:
        parser.error('--config is required for this command')
    try:
        if args.mode == 'uninstall':
            result = uninstall(args.workspace)
        elif args.mode == 'install':
            result = install(args.config,args.workspace)
        else:
            config = config_load(args.config)
            if args.mode == 'doctor':
                result = native_call(config,'doctor')
                if args.live:
                    request = {'request_id':str(uuid.uuid4()),'session_id':str(uuid.uuid4()),
                        'action':{'tool':'run_command','arguments':{'CommandLine':'printf guardian-connectivity-probe','Cwd':str(ROOT)}},
                        'cwd':str(ROOT),'environment':{'purpose':'review-only connectivity probe'},
                        'original_user_request':'Check reviewer model connectivity without executing any proposed action.',
                        'history':[{'role':'user','content':'Check reviewer model connectivity without executing any action.',
                                    'provenance':{'origin':'operator-invoked doctor --live'}}],
                        'permissions':config['permissions'],'evidence':{},'binding':str(uuid.uuid4())}
                    result=native_call(config,'review',request)
                    result['live_inference_validated']=result.get('status')=='reviewed'
            else:
                payload=read_input()
                review_started=True
                result=review(payload,config,args.mode=='hook',args.mode if args.mode!='hook' else 'review')
    except Exception as error:
        if config and args.mode in ('hook','review') and not review_started:
            try:
                audit.failure(config, None, payload, args.mode=='hook', error)
            except Exception as audit_error:
                sys.stderr.write(f'Guardian audit: {audit_error}\n')
        # A hook error must still print a hard-deny JSON and exit successfully;
        # some hosts ignore a failed command's stdout or fail open on exit != 0.
        sys.stderr.write(f'Guardian bridge: {type(error).__name__}: {error}\n')
        reason = FAILURE + f' ({type(error).__name__}: {str(error)[:300]})'
        result = {'decision':'deny','reason':reason} if args.mode=='hook' else {'decision':'block','status':'error','executed':False,'reason':reason}
    print(json.dumps(result,ensure_ascii=False))
    return 0 if args.mode=='hook' or result.get('status')!='error' else 1
