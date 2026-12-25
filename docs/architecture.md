# Architecture

## Big picture

The reviewer is a LangGraph agent started from the command line. It reads the pull request through GitHub's official
MCP server, analyzes a local checkout through its own Code Analysis MCP server, asks an LLM to investigate, and posts
a review only after you approve it. It also runs as a GitHub Action on every pull request, where the approval is a
required reviewer in a GitHub Environment ([Use it in your repo](../README.md#use-it-in-your-repo)); the diagrams
show the command-line run.

```mermaid
flowchart LR
    you(["You"])
    subgraph machine["Your machine"]
        reviewer["Code Reviewer<br/>CLI + LangGraph agent"]
        ghmcp["GitHub official MCP server<br/>pinned binary, stdio<br/>read-only mode, pull_request_read only"]
        analysis["Code Analysis MCP server<br/>stdio, read-only, 6 tools<br/>bandit, ruff, Python ast"]
        workspace[("WORKSPACE_DIR<br/>shallow checkout of the PR head")]
        cache[(".llm_cache")]
        publisher["Publisher"]
    end
    github["GitHub<br/>API and git"]
    llm["LLM provider<br/>Groq or Gemini<br/>OpenAI-compatible API"]

    you -->|"python -m reviewer review owner/repo N"| reviewer
    reviewer -->|"MCP: PR info, diff, CI status"| ghmcp
    ghmcp -->|"read token"| github
    github -->|"shallow git clone<br/>no token, no submodules"| workspace
    reviewer -->|"MCP: scans and code reading"| analysis
    analysis -->|"reads only inside, never runs the code"| workspace
    reviewer -->|"HTTPS: prompts include the reviewed code"| llm
    reviewer ---|"replies cached locally"| cache
    reviewer -->|"only after you answer y"| publisher
    publisher -->|"REST, write token: one COMMENT review<br/>only for ALLOWED_REPOS, never in a dry run"| github
```

- **Read and write are separate.** Everything that reads GitHub goes through the official MCP server with a read
  token, in read-only mode with a single tool. The only write is the publisher's one review, through the REST API
  with a separate write token, after your `y`.
- **The reviewed code is never run.** It is cloned without a token or submodules, and the analysis server only
  reads files inside `WORKSPACE_DIR` (symlinks resolved first).
- **The LLM sees the reviewed code.** Only review your own or public repositories.

## The LangGraph flow

Each box is a node of the graph in `reviewer/graph.py`. Yellow nodes call the LLM; the blue node pauses the graph
until you answer.

<!-- langgraph-flow: tests/test_architecture_md.py checks these node names against reviewer/graph.py -->
```mermaid
flowchart TD
    START(["Start: owner/repo and PR number"])
    fetch_pr["1. fetch_pr<br/>PR info, changed lines, CI status<br/>(GitHub MCP server)"]
    checkout["2. checkout<br/>shallow clone at the head commit"]
    static_scan["3. static_scan<br/>bandit + ruff, changed lines only"]
    investigate["4. investigate<br/>LLM agent loop, at most MAX_AGENT_ROUNDS rounds<br/>read_code, find_callers, find_tests_for, report_findings"]
    validate["5. validate<br/>code checks, then one LLM judge call"]
    human_approval{{"6. human_approval<br/>pause: y / n / e"}}
    publish["7. publish<br/>dry run: print the review<br/>real: post one COMMENT review"]
    STOP(["End"])

    START --> fetch_pr
    fetch_pr -->|"Python files changed"| checkout
    fetch_pr -->|"no Python files"| STOP
    checkout --> static_scan
    static_scan --> investigate
    investigate --> validate
    validate -->|"findings left"| human_approval
    validate -->|"no findings"| STOP
    human_approval -->|"y: approve"| publish
    human_approval -->|"n: reject"| STOP
    human_approval -->|"e: edit, show again"| human_approval
    human_approval -->|"e removed every finding"| STOP
    publish --> STOP

    classDef llm fill:#fff3cd,stroke:#b8860b,color:#000
    classDef pause fill:#dbeafe,stroke:#1f6feb,color:#000
    class investigate,validate llm
    class human_approval pause
```

| Step | What it does | LLM? |
|---|---|---|
| 1. fetch_pr | PR info, changed files, diff and CI status from the GitHub MCP server; keeps Python files and parses the diff into changed line numbers | No |
| 2. checkout | Shallow clone at the PR head commit into `WORKSPACE_DIR` (no token, no submodules) | No |
| 3. static_scan | bandit and ruff through the Code Analysis server, keeping only issues on changed lines | No |
| 4. investigate | A tool-using agent loop that ends with `report_findings`: candidate findings, each with evidence | Yes |
| 5. validate | Code checks (file, changed line, evidence, duplicates), then one batched LLM judge call | Partly |
| 6. human_approval | Pauses with LangGraph's `interrupt()`; you approve (`y`), reject (`n`) or edit (`e`) | No |
| 7. publish | Builds one review (summary + inline comments); posts it only outside a dry run, for repos in `ALLOWED_REPOS` | No |
