#!/usr/bin/env python3
"""
Use this job's GitHub token to get a short-lived OpenAI token, save it to a file, and keep that file fresh.

OpenAI's token expires when GitHub's does, which can be sooner than the job ends, so a background process
replaces it halfway through its life. Tokens are never printed, because GitHub can only mask secrets it knows about.
"""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Optional

OPENAI_AUDIENCE = 'https://api.openai.com/v1'
OPENAI_TOKEN_URL = 'https://auth.openai.com/oauth/token'
REQUEST_TIMEOUT_SECONDS = 20
RETRY_DELAY_SECONDS = 5
SETUP_ATTEMPTS = 3


class TokenError(Exception):
    """
    A token request that failed, with a message that is safe to print.
    """
    def __init__(self, message: str, isRetryable: bool) -> None:
        super().__init__(message)
        self.isRetryable = isRetryable


def requestJSON(service: str, url: str, headers: Dict[str, str], body: Optional[Dict[str, str]] = None) -> Dict:
    """
    Send a request and parse its JSON response. Error messages include OpenAI's explanation but never the request or a successful response.
    """
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers), timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            reason = json.loads(error.read())['error']['message']
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            reason = 'no explanation given'
        raise TokenError(f'{service} returned {error.code}: {reason}', isRetryable=error.code == 429 or error.code >= 500) from None
    except ValueError:
        raise TokenError(f'{service} returned a response that is not JSON', isRetryable=True) from None
    except (OSError, http.client.HTTPException) as error:
        raise TokenError(f'Could not reach {service}: {error}', isRetryable=True) from None


def saveNewToken(tokenFile: Path) -> float:
    """
    Get a new OpenAI token, swap it into the file, and return how many seconds it lasts.
    """
    audience = urllib.parse.quote(OPENAI_AUDIENCE, safe='')
    githubResponse = requestJSON(
        'GitHub',
        f"{os.environ['ACTIONS_ID_TOKEN_REQUEST_URL']}&audience={audience}",
        {'Authorization': f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"},
    )
    openAIResponse = requestJSON('OpenAI', OPENAI_TOKEN_URL, {'Content-Type': 'application/json'}, {
        'grant_type': 'urn:ietf:params:oauth:grant-type:token-exchange',
        'subject_token_type': 'urn:ietf:params:oauth:token-type:jwt',
        'subject_token': githubResponse['value'],
        'identity_provider_id': os.environ['OPENAI_IDENTITY_PROVIDER_ID'],
        'service_account_id': os.environ['OPENAI_SERVICE_ACCOUNT_ID'],
    })

    # Read both values first, so a response missing either one leaves the current token alone and no stray file behind.
    token = openAIResponse['access_token']
    lifetime = float(openAIResponse['expires_in'])

    # mkstemp makes the file readable only by this user, and replacing the old file in one move means a reader never sees part of a token.
    descriptor, newFile = tempfile.mkstemp(dir=tokenFile.parent)
    with os.fdopen(descriptor, 'w') as output:
        output.write(token)
    os.replace(newFile, tokenFile)
    return lifetime


def renewForever(tokenFile: Path, lifetime: float) -> None:
    """
    Replace the token halfway through its life until the runner stops this process at the end of the job.
    """
    delay = lifetime / 2
    while True:
        # A lifetime of zero or less must not crash this process or make it loop without pausing.
        time.sleep(max(delay, RETRY_DELAY_SECONDS))
        try:
            lifetime = saveNewToken(tokenFile)
            delay = lifetime / 2
            message = f'Renewed the OpenAI token. It lasts {lifetime:.0f} seconds.'
        # Stopping would leave the job without a token, and the current one may still have time left, so retry after any failure.
        except Exception as error:
            delay = RETRY_DELAY_SECONDS
            # Other errors can quote the request, including its token, so only name their type.
            reason = error if isinstance(error, TokenError) else type(error).__name__
            message = f'Could not renew the OpenAI token: {reason}'
        print(f'{time.strftime("%H:%M:%S")} {message}', flush=True)


def main() -> None:
    """
    Save the first token, so a setup mistake fails the job right away, then start renewing in the background.
    """
    if 'ACTIONS_ID_TOKEN_REQUEST_URL' not in os.environ:
        raise TokenError('This job cannot request a GitHub token. Add "id-token: write" to its permissions.', isRetryable=False)

    # The runner's temp folder is outside the checkout, so the token can't be swept into an uploaded artifact.
    folder = Path(tempfile.mkdtemp(prefix='openai-token-', dir=os.environ['RUNNER_TEMP']))
    tokenFile = folder / 'token'
    renewalLog = folder / 'renewal.log'

    for attempt in range(1, SETUP_ATTEMPTS + 1):
        try:
            lifetime = saveNewToken(tokenFile)
            break
        except TokenError as error:
            if not error.isRetryable or attempt == SETUP_ATTEMPTS:
                raise
            print(f'{error}. Trying again.', flush=True)
            time.sleep(RETRY_DELAY_SECONDS)

    # The step would wait for this process if it shared the step's output, so it writes to its own log.
    with renewalLog.open('w') as output:
        subprocess.Popen(
            [sys.executable, __file__, '--renew', str(tokenFile), str(lifetime)],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, start_new_session=True,
        )

    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        output.write(f'token-file={tokenFile}\nrenewal-log={renewalLog}\n')
    print(f'Saved an OpenAI token that lasts {lifetime:.0f} seconds. It will be renewed in the background.')


if __name__ == '__main__':
    try:
        if sys.argv[1:2] == ['--renew']:
            renewForever(Path(sys.argv[2]), float(sys.argv[3]))
        else:
            main()
    except TokenError as error:
        print(f'::error title=Could not get an OpenAI token::{error}')
        sys.exit(1)
