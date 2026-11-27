"""Business tools exposed to the Customer Support agent through AgentCore Gateway.

Each module has one Lambda handler (one Lambda function per tool, each with its own
least-privilege IAM role). Shared validation, error handling and logging live in
`common`.
"""
