import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {mkdirSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {describe, it} from 'node:test';
import {fileURLToPath} from 'node:url';

const SCRIPT = fileURLToPath(new URL('../scripts/validateImmutableActionRefs.sh', import.meta.url));
const DEFAULT_TIP = 'a'.repeat(40);
const PIN = 'b'.repeat(40);

type Fixture = {
    pin?: string;
    remoteRefs?: string;
    comparison?: {status: string; baseSha: string; mergeBaseSha: string};
    tokenlessCI?: boolean;
};

function runValidator({pin = PIN, remoteRefs = `${DEFAULT_TIP}\tHEAD`, comparison, tokenlessCI = false}: Fixture) {
    const directory = mkdtempSync(path.join(tmpdir(), 'validate-action-refs-'));
    try {
        const workflows = path.join(directory, '.github', 'workflows');
        mkdirSync(workflows, {recursive: true});
        writeFileSync(path.join(workflows, 'test.yml'), `steps:\n  - uses: example/action/nested@${pin}\n`);
        writeFileSync(path.join(directory, 'git'), '#!/bin/bash\n[[ "$*" == "$EXPECTED_GIT" ]] || exit 98\nprintf "%s\\n" "$REMOTE_REFS"\n', {mode: 0o755});
        writeFileSync(
            path.join(directory, 'gh'),
            '#!/bin/bash\n[[ "$GITHUB_ACTIONS" == "false" && "$*" == "api --hostname github.com $EXPECTED_ENDPOINT" ]] || exit 98\nprintf "%s" "$API_RESPONSE"\n[[ -n "$API_RESPONSE" ]]\n',
            {
                mode: 0o755,
            },
        );
        writeFileSync(
            path.join(directory, 'curl'),
            '#!/bin/bash\n[[ "$GITHUB_ACTIONS" == "true" && "$7" == "https://api.github.com/$EXPECTED_ENDPOINT" ]] || exit 98\nprintf "%s" "$API_RESPONSE"\n[[ -n "$API_RESPONSE" ]]\n',
            {
                mode: 0o755,
            },
        );

        const response = comparison
            ? Object.fromEntries<string | {sha: string}>([
                  ['status', comparison.status],
                  ['base_commit', {sha: comparison.baseSha}],
                  ['merge_base_commit', {sha: comparison.mergeBaseSha}],
              ])
            : undefined;
        const result = spawnSync('bash', [SCRIPT], {
            cwd: directory,
            encoding: 'utf8',
            env: {
                ...process.env,
                PATH: `${directory}:${process.env.PATH ?? ''}`,
                REPO_ROOT: '.',
                EXPECTED_GIT: `ls-remote --quiet https://github.com/example/action HEAD refs/*/${pin}*`,
                EXPECTED_ENDPOINT: `repos/example/action/compare/${DEFAULT_TIP}...${pin}?per_page=1`,
                REMOTE_REFS: remoteRefs,
                GITHUB_ACTIONS: String(tokenlessCI),
                GH_TOKEN: '',
                GITHUB_TOKEN: '',
                API_RESPONSE: response ? JSON.stringify(response) : '',
            },
        });
        return {status: result.status, output: `${result.stdout}${result.stderr}`};
    } finally {
        rmSync(directory, {recursive: true, force: true});
    }
}

describe('validateImmutableActionRefs', () => {
    it('accepts the default branch tip and its ancestors', () => {
        for (const [status, pin] of [
            ['identical', DEFAULT_TIP],
            ['behind', PIN],
        ]) {
            const result = runValidator({pin, comparison: {status, baseSha: DEFAULT_TIP, mergeBaseSha: pin}});
            assert.equal(result.status, 0, result.output);
        }
    });

    it('rejects a fork or other unmerged commit', () => {
        const result = runValidator({comparison: {status: 'diverged', baseSha: DEFAULT_TIP, mergeBaseSha: 'c'.repeat(40)}});
        assert.equal(result.status, 1);
        assert.match(result.output, /not in the history of the default branch/);
    });

    it('requires the comparison to use the exact default tip and pin', () => {
        const unexpected = 'c'.repeat(40);
        for (const [base, mergeBase] of [
            [unexpected, PIN],
            [DEFAULT_TIP, unexpected],
        ]) {
            const result = runValidator({comparison: {status: 'behind', baseSha: base, mergeBaseSha: mergeBase}});
            assert.equal(result.status, 1);
            assert.match(result.output, /not in the history of the default branch/);
        }
    });

    it('rejects SHA-shaped branches and tags even when the SHA is an ancestor', () => {
        for (const refType of ['heads', 'tags']) {
            const result = runValidator({
                remoteRefs: `${DEFAULT_TIP}\tHEAD\n${DEFAULT_TIP}\trefs/${refType}/${PIN}`,
                comparison: {status: 'behind', baseSha: DEFAULT_TIP, mergeBaseSha: PIN},
            });
            assert.equal(result.status, 1);
            assert.match(result.output, /Found remote branch or tag that looks like a commit hash/);
        }
    });

    it('fails closed when GitHub cannot compare the commits', () => {
        const result = runValidator({});
        assert.equal(result.status, 1);
        assert.match(result.output, /Could not compare/);
    });

    it('can compare public commits in CI without a workflow token', () => {
        const result = runValidator({tokenlessCI: true, comparison: {status: 'behind', baseSha: DEFAULT_TIP, mergeBaseSha: PIN}});
        assert.equal(result.status, 0, result.output);
    });
});
