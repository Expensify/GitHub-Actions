# setup-openai-token

Composite action that lets a job call OpenAI without a stored API key. It proves the job's identity to OpenAI with a GitHub token, gets back a short-lived OpenAI token through [workload identity federation](https://developers.openai.com/api/docs/guides/workload-identity-federation/github-actions), and saves that to a file.

OpenAI's token expires when GitHub's does, currently after 5 minutes, so the action replaces the file's contents halfway through each token's life until the job ends. **Read the file for every request** instead of loading it once.

## Usage

```yml
permissions:
  contents: read
  # Lets the job request a GitHub token. It doesn't grant write access to anything.
  id-token: write

steps:
  - name: Set up an OpenAI token
    id: openai
    uses: Expensify/GitHub-Actions/setup-openai-token@main
    with:
      service-account-id: user-...
      identity-provider-id: idp_...

  - name: Call OpenAI
    run: curl --silent https://api.openai.com/v1/models --header "Authorization: Bearer $(cat "$TOKEN_FILE")"
    env:
      TOKEN_FILE: ${{ steps.openai.outputs.token-file }}

  # Renewals run in the background, so this is the only place a failed one shows up.
  - name: Show OpenAI token renewals
    if: always() && steps.openai.outputs.renewal-log
    run: cat "${{ steps.openai.outputs.renewal-log }}"
```

The service account needs a mapping in OpenAI that matches the workflow.

## Inputs

| Input                  | Required | Description                                                                                                 |
| ---------------------- | -------- | ----------------------------------------------------------------------------------------------------------- |
| `service-account-id`   | Yes      | OpenAI service account to act as                                                                            |
| `identity-provider-id` | Yes      | OpenAI workload identity provider that trusts GitHub Actions. Its audience must be `https://api.openai.com/v1` |

This repository is public, so pass the IDs from the calling workflow and don't add them here.

## Outputs

| Output        | Description                                                              |
| ------------- | ------------------------------------------------------------------------ |
| `token-file`  | File holding the current token, readable only by the user running the job |
| `renewal-log` | Log of the background renewals, for debugging                            |

GitHub can't mask renewed tokens in logs, so never print the file.
