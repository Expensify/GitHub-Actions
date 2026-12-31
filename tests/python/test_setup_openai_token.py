"""
Test the OpenAI token setup against local stand-ins for GitHub and OpenAI.
"""
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import setupOpenAIToken as subject


class SetupOpenAITokenTests(unittest.TestCase):
    """
    Cover the first token, renewal, retries, and what gets printed.
    """
    def setUp(self):
        self.requests = requests = []
        self.openAIResponses = openAIResponses = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append({'path': self.path, 'authorization': self.headers['Authorization']})
                self.respond(200, {'value': 'github-token'})

            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.respond(*openAIResponses.pop(0))

            def respond(self, status, body, headers={}):
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.outputFile = Path(temporary.name) / 'output'
        environment = {
            'ACTIONS_ID_TOKEN_REQUEST_URL': f'{url}/github?version=1',
            'ACTIONS_ID_TOKEN_REQUEST_TOKEN': 'request-token',
            'OPENAI_IDENTITY_PROVIDER_ID': 'idp_test',
            'OPENAI_SERVICE_ACCOUNT_ID': 'user-test',
            'RUNNER_TEMP': temporary.name,
            'GITHUB_OUTPUT': str(self.outputFile),
        }
        self.printed = io.StringIO()
        self.sleep = mock.Mock()
        self.startProcess = mock.Mock()
        for patch in (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(subject, 'OPENAI_TOKEN_URL', f'{url}/openai'),
            mock.patch.object(subject.time, 'sleep', self.sleep),
            mock.patch.object(subject.subprocess, 'Popen', self.startProcess),
            contextlib.redirect_stdout(self.printed),
        ):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)

    def testSavesFirstTokenAndStartsRenewing(self):
        self.openAIResponses.append((200, {'access_token': 'openai-token', 'expires_in': 300}))

        subject.main()

        outputs = dict(line.split('=', 1) for line in self.outputFile.read_text().splitlines())
        tokenFile = Path(outputs['token-file'])
        self.assertEqual(tokenFile.read_text(), 'openai-token')
        self.assertEqual(stat.S_IMODE(tokenFile.stat().st_mode), 0o600)
        self.assertEqual(self.startProcess.call_args.args[0][-3:], ['--renew', str(tokenFile), '300.0'])

        githubRequest, openAIRequest = self.requests
        self.assertEqual(parse_qs(urlparse(githubRequest['path']).query)['audience'], ['https://api.openai.com/v1'])
        self.assertEqual(githubRequest['authorization'], 'Bearer request-token')
        self.assertEqual(openAIRequest['subject_token'], 'github-token')
        self.assertEqual(openAIRequest['identity_provider_id'], 'idp_test')
        self.assertEqual(openAIRequest['service_account_id'], 'user-test')

        for secret in ('openai-token', 'github-token', 'request-token'):
            self.assertNotIn(secret, self.printed.getvalue().replace(str(tokenFile), ''))

    def testMissingPermission(self):
        del os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']

        with self.assertRaisesRegex(subject.TokenError, 'id-token: write'):
            subject.main()

        self.assertEqual(self.requests, [])

    def testRejectedMapping(self):
        self.openAIResponses.append((401, {'error': {'message': 'The mapping does not match.'}}))

        with self.assertRaisesRegex(subject.TokenError, 'OpenAI returned 401: The mapping does not match.'):
            subject.main()

        self.sleep.assert_not_called()
        self.startProcess.assert_not_called()
        self.assertFalse(self.outputFile.exists())

    def testTemporaryFailureDuringSetup(self):
        self.openAIResponses += [(503, {}), (200, {'access_token': 'openai-token', 'expires_in': 300})]

        subject.main()

        self.startProcess.assert_called_once()

    def testRenewalAfterBadResponses(self):
        tokenFile = Path(os.environ['RUNNER_TEMP']) / 'token'
        tokenFile.write_text('first-token')
        self.openAIResponses += [
            (401, {'error': {'message': 'Not now.'}}),
            # A gateway error whose connection drops partway through the body
            (502, {}, {'Content-Length': '1000'}),
            (200, None),
            (200, {'expires_in': 100}),
            (200, {'access_token': 'token-without-lifetime'}),
            (200, {'access_token': 'second-token', 'expires_in': 100}),
            (200, {'access_token': 'expired-token', 'expires_in': -10}),
            (200, {'access_token': 'third-token', 'expires_in': 0}),
        ]
        tokensWhileWaiting = []

        def sleep(seconds):
            tokensWhileWaiting.append((seconds, tokenFile.read_text()))
            if len(tokensWhileWaiting) == 9:
                raise KeyboardInterrupt

        self.sleep.side_effect = sleep

        with self.assertRaises(KeyboardInterrupt):
            subject.renewForever(tokenFile, 300)

        self.assertEqual(tokensWhileWaiting, [
            (150, 'first-token'),
            *[(subject.RETRY_DELAY_SECONDS, 'first-token')] * 5,
            (50, 'second-token'),
            (subject.RETRY_DELAY_SECONDS, 'expired-token'),
            (subject.RETRY_DELAY_SECONDS, 'third-token'),
        ])
        self.assertEqual(list(tokenFile.parent.iterdir()), [tokenFile])
        self.assertNotIn('second-token', self.printed.getvalue())


if __name__ == '__main__':
    unittest.main()
